"""店铺任务队列的入队、领取、租约、Fencing 与回收。"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app.config import get_settings
from app.enums import CLAIMABLE_STATUSES, TERMINAL_STATUSES, TaskStatus
from app.models.task import ShopTaskQueue
from app.repositories.errors import LeaseLostError
from app.utils import utcnow

TERMINAL_VALUES = tuple(status.value for status in TERMINAL_STATUSES)


@dataclass(frozen=True, slots=True)
class ClaimedTask:
    """领取成功后返回的任务快照，已脱离 Session，可安全跨事务传递。"""

    id: int
    shop_id: int
    task_type: str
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


def enqueue(
    session: Session,
    shop_id: int,
    task_type: str,
    payload: dict[str, Any] | None = None,
    *,
    max_attempts: int = 3,
    delay_seconds: float = 0.0,
) -> ShopTaskQueue:
    """入队一个 PENDING 任务；不 commit。

    delay_seconds > 0 时任务会在一段时间后才「到期」，
    领取方需要按 available_at 过滤。
    """
    task = ShopTaskQueue(
        shop_id=shop_id,
        task_type=task_type,
        payload=payload or {},
        status=TaskStatus.PENDING,
        max_attempts=max_attempts,
        available_at=utcnow() + timedelta(seconds=delay_seconds),
    )
    session.add(task)
    session.flush()  # 立刻 INSERT，拿到自增 id
    return task


def get_task(session: Session, task_id: int) -> ShopTaskQueue | None:
    """按主键查询任务。"""
    return session.get(ShopTaskQueue, task_id)


def list_pending(session: Session, shop_id: int) -> list[ShopTaskQueue]:
    """按 id 升序返回该店铺可执行（PENDING / RETRY_WAIT）的任务。

    这是查询辅助，不做队首过滤，也不代表领取；领取请使用 claim_one。
    """
    stmt = (
        select(ShopTaskQueue)
        .where(
            ShopTaskQueue.shop_id == shop_id,
            ShopTaskQueue.status.in_(CLAIMABLE_STATUSES),
        )
        .order_by(ShopTaskQueue.id.asc())
    )
    return list(session.scalars(stmt).all())


def claim_one(
    session: Session,
    *,
    now: datetime | None = None,
) -> ClaimedTask | None:
    """领取一个可执行任务；不 commit。

    条件：
    - 同店严格队首：更早的非终态任务会挡住后面的任务；
    - 状态可领取、已到期、未超过最大尝试次数；
    - 用 FOR UPDATE SKIP LOCKED 让多个 Worker 并行领取。
    """
    current = _current_time(now)
    settings = get_settings()
    earlier = aliased(ShopTaskQueue)
    earlier_open = (
        select(earlier.id)
        .where(
            earlier.shop_id == ShopTaskQueue.shop_id,
            earlier.id < ShopTaskQueue.id,
            earlier.status.notin_(TERMINAL_VALUES),
        )
        .exists()
    )
    stmt = (
        select(ShopTaskQueue)
        .where(
            ShopTaskQueue.status.in_(CLAIMABLE_STATUSES),
            ShopTaskQueue.available_at <= current,
            ShopTaskQueue.attempts < ShopTaskQueue.max_attempts,
            ~earlier_open,
        )
        .order_by(ShopTaskQueue.id.asc())
        .limit(1)
        .with_for_update(skip_locked=True, of=ShopTaskQueue)
    )
    candidate = session.scalars(stmt).first()
    if candidate is None:
        return None

    token = secrets.token_hex(16)
    expires = current + timedelta(seconds=settings.lease_seconds)
    new_epoch = candidate.run_epoch + 1
    new_attempts = candidate.attempts + 1
    try:
        with session.begin_nested():
            candidate.status = TaskStatus.RUNNING
            candidate.lease_token = token
            candidate.lease_expires_at = expires
            candidate.run_epoch = new_epoch
            candidate.attempts = new_attempts
            candidate.updated_at = current
            session.flush()
    except IntegrityError:
        # 同店唯一 RUNNING 兜底：另一个 Worker 抢先拿走了这个店铺。
        return None

    return ClaimedTask(
        id=candidate.id,
        shop_id=candidate.shop_id,
        task_type=candidate.task_type,
        payload=candidate.payload,
        lease_token=token,
        run_epoch=new_epoch,
        lease_expires_at=expires,
        attempts=new_attempts,
        max_attempts=candidate.max_attempts,
    )


def renew(
    session: Session,
    task_id: int,
    lease_token: str,
    run_epoch: int,
    *,
    now: datetime | None = None,
) -> datetime:
    """续租一个仍持有执行权的 RUNNING 任务，返回新的过期时间。"""
    current = _current_time(now)
    settings = get_settings()
    expires = current + timedelta(seconds=settings.lease_seconds)
    stmt = (
        update(ShopTaskQueue)
        .where(
            ShopTaskQueue.id == task_id,
            ShopTaskQueue.status == TaskStatus.RUNNING,
            ShopTaskQueue.lease_token == lease_token,
            ShopTaskQueue.run_epoch == run_epoch,
            ShopTaskQueue.lease_expires_at.is_not(None),
            ShopTaskQueue.lease_expires_at > current,
        )
        .values(lease_expires_at=expires, updated_at=current)
        .execution_options(synchronize_session=False)
    )
    result = cast(CursorResult[Any], session.execute(stmt))
    if result.rowcount != 1:
        raise LeaseLostError(f"任务 {task_id} 的租约已失效")
    return expires


def complete(
    session: Session,
    task_id: int,
    lease_token: str,
    run_epoch: int,
    *,
    now: datetime | None = None,
) -> None:
    """提交成功；令牌、epoch、状态不匹配时抛 LeaseLostError。"""
    current = _current_time(now)
    stmt = (
        update(ShopTaskQueue)
        .where(
            ShopTaskQueue.id == task_id,
            ShopTaskQueue.status == TaskStatus.RUNNING,
            ShopTaskQueue.lease_token == lease_token,
            ShopTaskQueue.run_epoch == run_epoch,
        )
        .values(
            status=TaskStatus.SUCCESS,
            lease_token=None,
            lease_expires_at=None,
            last_error=None,
            updated_at=current,
        )
        .execution_options(synchronize_session=False)
    )
    result = cast(CursorResult[Any], session.execute(stmt))
    if result.rowcount != 1:
        raise LeaseLostError(f"任务 {task_id} 的租约已失效")


def _lock_owned_task(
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


def fail(
    session: Session,
    task_id: int,
    lease_token: str,
    run_epoch: int,
    *,
    error: str,
    retryable: bool = True,
    now: datetime | None = None,
) -> TaskStatus:
    """提交失败；返回进入的状态（RETRY_WAIT 或 FAILED）。"""
    current = _current_time(now)
    task = _lock_owned_task(session, task_id, lease_token, run_epoch)

    if retryable and task.attempts < task.max_attempts:
        new_status = TaskStatus.RETRY_WAIT
        task.available_at = current + timedelta(seconds=_backoff_seconds(task.attempts))
    else:
        new_status = TaskStatus.FAILED

    task.status = new_status
    task.lease_token = None
    task.lease_expires_at = None
    task.last_error = error
    task.updated_at = current
    session.flush()
    return new_status


def mark_uncertain(
    session: Session,
    task_id: int,
    lease_token: str,
    run_epoch: int,
    *,
    error: str,
    now: datetime | None = None,
) -> None:
    """标记结果未知：不自动重试，等待对账或人工处理。"""
    current = _current_time(now)
    task = _lock_owned_task(session, task_id, lease_token, run_epoch)
    task.status = TaskStatus.UNCERTAIN
    task.lease_token = None
    task.lease_expires_at = None
    task.last_error = error
    task.updated_at = current
    session.flush()


def reap_expired(
    session: Session,
    *,
    now: datetime | None = None,
    limit: int = 100,
) -> int:
    """回收到期租约；返回回收的任务数。"""
    if limit <= 0:
        raise ValueError("limit 必须大于 0")
    current = _current_time(now)
    settings = get_settings()
    threshold = current - timedelta(seconds=settings.lease_grace_seconds)
    stmt = (
        select(ShopTaskQueue)
        .where(
            ShopTaskQueue.status == TaskStatus.RUNNING,
            ShopTaskQueue.lease_expires_at.is_not(None),
            ShopTaskQueue.lease_expires_at < threshold,
        )
        .order_by(ShopTaskQueue.lease_expires_at.asc(), ShopTaskQueue.id.asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    tasks = list(session.scalars(stmt).all())
    count = 0
    for task in tasks:
        if task.status != TaskStatus.RUNNING:
            continue
        if task.attempts >= task.max_attempts:
            task.status = TaskStatus.FAILED
            task.last_error = "lease expired; max attempts reached"
        else:
            task.status = TaskStatus.RETRY_WAIT
            task.available_at = current + timedelta(seconds=_backoff_seconds(task.attempts))
            task.last_error = "lease expired"
        task.lease_token = None
        task.lease_expires_at = None
        task.updated_at = current
        count += 1
    if count:
        session.flush()
    return count
