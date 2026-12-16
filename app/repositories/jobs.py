"""同步作业与分片的仓储。

M1 阶段只做「创建作业 + 生成分片 + 读取」，Barrier / Publish 在 M2。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.enums import ChunkStatus, JobStatus
from app.models.job import SyncJob, SyncJobChunk


def create_job(
    session: Session,
    shop_id: int,
    *,
    job_type: str,
    total_items: int,
    chunk_size: int,
    queue_id: int | None = None,
    payload: dict[str, Any] | None = None,
) -> SyncJob:
    """创建作业并按 chunk_size 生成分片；不 commit。

    total_chunks 在创建时一次算定、之后不可变：
    Barrier 需要一个固定目标，边跑边加会让「是否完成」的判断产生竞争。
    """
    if total_items <= 0:
        raise ValueError("total_items 必须大于 0")
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须大于 0")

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
            )
        )
    session.flush()
    return job


def get_job(session: Session, job_id: int) -> SyncJob | None:
    return session.get(SyncJob, job_id)


def list_chunks(session: Session, job_id: int) -> list[SyncJobChunk]:
    """按 idx 升序返回作业的全部分片。"""
    stmt = (
        select(SyncJobChunk).where(SyncJobChunk.job_id == job_id).order_by(SyncJobChunk.idx.asc())
    )
    return list(session.scalars(stmt).all())
