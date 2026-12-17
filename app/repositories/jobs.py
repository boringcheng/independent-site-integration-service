"""同步作业与分片的仓储：创建、领取、Barrier、发布。"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from app.config import get_settings
from app.enums import (
    CLAIMABLE_CHUNK_STATUSES,
    ChunkStatus,
    JobStatus,
    TaskStatus,
)
from app.models.job import SyncJob, SyncJobChunk
from app.models.task import ShopTaskQueue
from app.repositories.errors import LeaseLostError
from app.utils import utcnow


@dataclass(frozen=True, slots=True)
class ClaimedChunk:
    """领取成功后返回的分片快照，已脱离 Session。"""

    id: int
    job_id: int
    idx: int
    payload: dict[str, Any]
    lease_token: str
    run_epoch: int
    lease_expires_at: datetime
    attempts: int
    max_attempts: int


def _current_time(now: datetime | None) -> datetime:
    return now if now is not None else utcnow()


def _backoff_seconds(attempts: int) -> int:
    settings = get_settings()
    exponent = max(attempts - 1, 0)
    return min(settings.retry_base_seconds * (1 << exponent), settings.retry_max_seconds)


def _positive_int(payload: dict[str, Any], key: str) -> int:
    value = payload.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"任务 payload.{key} 必须是正整数")
    return value


def _lock_task_for_job(
    session: Session,
    task_id: int,
    lease_token: str,
    run_epoch: int,
) -> ShopTaskQueue:
    task = session.scalars(
        select(ShopTaskQueue).where(ShopTaskQueue.id == task_id).with_for_update()
    ).one_or_none()
    if (
        task is None
        or task.status != TaskStatus.RUNNING
        or task.lease_token != lease_token
        or task.run_epoch != run_epoch
    ):
        raise LeaseLostError(f"任务 {task_id} 的租约已失效")
    return task


def _lock_owned_chunk(
    session: Session,
    chunk_id: int,
    lease_token: str,
    run_epoch: int,
) -> SyncJobChunk:
    chunk = session.scalars(
        select(SyncJobChunk).where(SyncJobChunk.id == chunk_id).with_for_update()
    ).one_or_none()
    if (
        chunk is None
        or chunk.status != ChunkStatus.RUNNING
        or chunk.lease_token != lease_token
        or chunk.run_epoch != run_epoch
    ):
        raise LeaseLostError(f"分片 {chunk_id} 的租约已失效")
    return chunk


def _lock_running_job(session: Session, job_id: int) -> SyncJob:
    job = session.scalars(
        select(SyncJob).where(SyncJob.id == job_id).with_for_update()
    ).one_or_none()
    if job is None or job.status != JobStatus.RUNNING:
        raise LeaseLostError(f"作业 {job_id} 已结束")
    if job.finished_chunks + job.failed_chunks >= job.total_chunks:
        raise LeaseLostError(f"作业 {job_id} 的分片已全部终态")
    return job


def _finalize_job_if_ready(session: Session, job: SyncJob, *, now: datetime) -> JobStatus:
    if job.status != JobStatus.RUNNING:
        return JobStatus(job.status)
    if job.finished_chunks + job.failed_chunks != job.total_chunks:
        return JobStatus(job.status)

    new_status = JobStatus.SUCCESS if job.failed_chunks == 0 else JobStatus.FAILED
    job.status = new_status
    job.finished_at = now

    if job.queue_id is not None:
        task = session.scalars(
            select(ShopTaskQueue).where(ShopTaskQueue.id == job.queue_id).with_for_update()
        ).one_or_none()
        if task is not None and task.status == TaskStatus.BLOCKED:
            task.status = (
                TaskStatus.SUCCESS if new_status == JobStatus.SUCCESS else TaskStatus.FAILED
            )
            task.last_error = None if new_status == JobStatus.SUCCESS else f"job {job.id} failed"
            task.updated_at = now
    return new_status


def create_job(
    session: Session,
    shop_id: int,
    *,
    job_type: str,
    total_items: int,
    chunk_size: int,
    queue_id: int | None = None,
    payload: dict[str, Any] | None = None,
    max_attempts: int = 3,
) -> SyncJob:
    """创建作业并按 chunk_size 生成分片；不 commit。

    total_chunks 在创建时一次算定、之后不可变：
    Barrier 需要一个固定目标，边跑边加会让「是否完成」的判断产生竞争。
    """
    if total_items <= 0:
        raise ValueError("total_items 必须大于 0")
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须大于 0")
    if max_attempts <= 0:
        raise ValueError("max_attempts 必须大于 0")

    # 整数除法向上取整，避免浮点在超大数上的精度问题
    total_chunks = (total_items + chunk_size - 1) // chunk_size

    job = SyncJob(
        shop_id=shop_id,
        queue_id=queue_id,
        job_type=job_type,
        status=JobStatus.RUNNING,
        total_chunks=total_chunks,
        payload=payload or {},
    )
    session.add(job)
    session.flush()  # 先拿到 job.id，分片要用

    for idx in range(total_chunks):
        session.add(
            SyncJobChunk(
                job_id=job.id,
                idx=idx,
                status=ChunkStatus.PENDING,
                payload={"offset": idx * chunk_size, "limit": chunk_size},
                max_attempts=max_attempts,
            )
        )
    session.flush()
    return job


def create_job_for_task(
    session: Session,
    task_id: int,
    lease_token: str,
    run_epoch: int,
    *,
    now: datetime | None = None,
) -> SyncJob:
    """为已领取的任务创建作业，并把任务置为 BLOCKED；不 commit。"""
    current = _current_time(now)
    task = _lock_task_for_job(session, task_id, lease_token, run_epoch)
    total_items = _positive_int(task.payload, "total_items")
    chunk_size = _positive_int(task.payload, "chunk_size")
    job = create_job(
        session,
        task.shop_id,
        job_type=task.task_type,
        total_items=total_items,
        chunk_size=chunk_size,
        queue_id=task.id,
        payload=task.payload,
    )
    task.status = TaskStatus.BLOCKED
    task.lease_token = None
    task.lease_expires_at = None
    task.updated_at = current
    session.flush()
    return job


def claim_chunk(
    session: Session,
    *,
    now: datetime | None = None,
) -> ClaimedChunk | None:
    """领取一个属于 RUNNING 作业的分片；不 commit。"""
    current = _current_time(now)
    settings = get_settings()
    # 注意：不要把 sync_jobs 的 EXISTS 子查询放进带 FOR UPDATE 的语句。
    # MySQL 在 EXISTS + 索引范围 + SKIP LOCKED 下会锁住范围，导致并发 Worker 直接拿不到
    # 下一行（CI 的并发用例曾因此偶发只领到一个分片）；这里先锁分片，再用普通读校验作业状态。
    stmt = (
        select(SyncJobChunk)
        .where(
            SyncJobChunk.status.in_(CLAIMABLE_CHUNK_STATUSES),
            SyncJobChunk.available_at <= current,
            SyncJobChunk.attempts < SyncJobChunk.max_attempts,
        )
        .order_by(SyncJobChunk.id.asc())
        .limit(1)
        .with_for_update(skip_locked=True, of=SyncJobChunk)
    )
    candidate = session.scalars(stmt).first()
    if candidate is None:
        return None
    job_status = session.scalar(select(SyncJob.status).where(SyncJob.id == candidate.job_id))
    if job_status != JobStatus.RUNNING:
        return None

    token = secrets.token_hex(16)
    expires = current + timedelta(seconds=settings.lease_seconds)
    new_epoch = candidate.run_epoch + 1
    new_attempts = candidate.attempts + 1
    candidate.status = ChunkStatus.RUNNING
    candidate.lease_token = token
    candidate.lease_expires_at = expires
    candidate.run_epoch = new_epoch
    candidate.attempts = new_attempts
    candidate.updated_at = current
    session.flush()

    return ClaimedChunk(
        id=candidate.id,
        job_id=candidate.job_id,
        idx=candidate.idx,
        payload=candidate.payload,
        lease_token=token,
        run_epoch=new_epoch,
        lease_expires_at=expires,
        attempts=new_attempts,
        max_attempts=candidate.max_attempts,
    )


def renew_chunk(
    session: Session,
    chunk_id: int,
    lease_token: str,
    run_epoch: int,
    *,
    now: datetime | None = None,
) -> datetime:
    current = _current_time(now)
    settings = get_settings()
    expires = current + timedelta(seconds=settings.lease_seconds)
    stmt = (
        update(SyncJobChunk)
        .where(
            SyncJobChunk.id == chunk_id,
            SyncJobChunk.status == ChunkStatus.RUNNING,
            SyncJobChunk.lease_token == lease_token,
            SyncJobChunk.run_epoch == run_epoch,
            SyncJobChunk.lease_expires_at.is_not(None),
            SyncJobChunk.lease_expires_at > current,
        )
        .values(lease_expires_at=expires, updated_at=current)
        .execution_options(synchronize_session=False)
    )
    result = cast(CursorResult[Any], session.execute(stmt))
    if result.rowcount != 1:
        raise LeaseLostError(f"分片 {chunk_id} 的租约已失效")
    return expires


def complete_chunk(
    session: Session,
    chunk_id: int,
    lease_token: str,
    run_epoch: int,
    *,
    now: datetime | None = None,
) -> JobStatus:
    """提交分片成功；达到 Barrier 时推进作业并回写任务。"""
    current = _current_time(now)
    chunk = _lock_owned_chunk(session, chunk_id, lease_token, run_epoch)
    job = _lock_running_job(session, chunk.job_id)

    chunk.status = ChunkStatus.SUCCESS
    chunk.lease_token = None
    chunk.lease_expires_at = None
    chunk.last_error = None
    chunk.updated_at = current
    job.finished_chunks += 1
    status = _finalize_job_if_ready(session, job, now=current)
    session.flush()
    return status


def fail_chunk(
    session: Session,
    chunk_id: int,
    lease_token: str,
    run_epoch: int,
    *,
    error: str,
    retryable: bool = True,
    now: datetime | None = None,
) -> ChunkStatus:
    """提交分片失败；永久失败会推进 Job 的 failed_chunks。"""
    current = _current_time(now)
    chunk = _lock_owned_chunk(session, chunk_id, lease_token, run_epoch)
    job = _lock_running_job(session, chunk.job_id)

    if retryable and chunk.attempts < chunk.max_attempts:
        new_status = ChunkStatus.RETRY_WAIT
        chunk.available_at = current + timedelta(seconds=_backoff_seconds(chunk.attempts))
    else:
        new_status = ChunkStatus.FAILED
        job.failed_chunks += 1

    chunk.status = new_status
    chunk.lease_token = None
    chunk.lease_expires_at = None
    chunk.last_error = error
    chunk.updated_at = current
    if new_status == ChunkStatus.FAILED:
        _finalize_job_if_ready(session, job, now=current)
    session.flush()
    return new_status


def reap_expired_chunks(
    session: Session,
    *,
    now: datetime | None = None,
    limit: int = 100,
) -> int:
    """回收到期分片；返回处理数量。"""
    if limit <= 0:
        raise ValueError("limit 必须大于 0")
    current = _current_time(now)
    settings = get_settings()
    threshold = current - timedelta(seconds=settings.lease_grace_seconds)
    job_running = (
        select(SyncJob.id)
        .where(
            SyncJob.id == SyncJobChunk.job_id,
            SyncJob.status == JobStatus.RUNNING,
        )
        .exists()
    )
    stmt = (
        select(SyncJobChunk)
        .where(
            SyncJobChunk.status == ChunkStatus.RUNNING,
            SyncJobChunk.lease_expires_at.is_not(None),
            SyncJobChunk.lease_expires_at < threshold,
            job_running,
        )
        .order_by(SyncJobChunk.lease_expires_at.asc(), SyncJobChunk.id.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    chunks = list(session.scalars(stmt).all())
    count = 0
    for chunk in chunks:
        if chunk.status != ChunkStatus.RUNNING:
            continue
        job = _lock_running_job(session, chunk.job_id)
        if chunk.attempts >= chunk.max_attempts:
            chunk.status = ChunkStatus.FAILED
            job.failed_chunks += 1
            chunk.last_error = "lease expired; max attempts reached"
        else:
            chunk.status = ChunkStatus.RETRY_WAIT
            chunk.available_at = current + timedelta(seconds=_backoff_seconds(chunk.attempts))
            chunk.last_error = "lease expired"
        chunk.lease_token = None
        chunk.lease_expires_at = None
        chunk.updated_at = current
        if chunk.status == ChunkStatus.FAILED:
            _finalize_job_if_ready(session, job, now=current)
        count += 1
    if count:
        session.flush()
    return count


def publish_once(
    session: Session,
    job_id: int,
    *,
    now: datetime | None = None,
) -> bool:
    """只允许 SUCCESS 作业被发布一次；返回是否获得发布权。"""
    current = _current_time(now)
    stmt = (
        update(SyncJob)
        .where(
            SyncJob.id == job_id,
            SyncJob.status == JobStatus.SUCCESS,
            SyncJob.published_at.is_(None),
        )
        .values(published_at=current)
        .execution_options(synchronize_session=False)
    )
    result = cast(CursorResult[Any], session.execute(stmt))
    return result.rowcount == 1


def get_job(session: Session, job_id: int) -> SyncJob | None:
    return session.get(SyncJob, job_id)


def list_chunks(session: Session, job_id: int) -> list[SyncJobChunk]:
    """按 idx 升序返回作业的全部分片。"""
    stmt = (
        select(SyncJobChunk).where(SyncJobChunk.job_id == job_id).order_by(SyncJobChunk.idx.asc())
    )
    return list(session.scalars(stmt).all())
