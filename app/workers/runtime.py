"""Celery Worker 的单次 DB 领取/执行运行时。"""

from __future__ import annotations

import logging
import os
import socket
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.db import build_engine
from app.enums import CLAIMABLE_CHUNK_STATUSES, CLAIMABLE_STATUSES, JobStatus
from app.models.job import SyncJobChunk
from app.models.task import ShopTaskQueue
from app.repositories.errors import LeaseLostError
from app.repositories.jobs import (
    ClaimedChunk,
    claim_chunk,
    complete_chunk,
    fail_chunk,
    publish_once,
    reap_expired_chunks,
)
from app.repositories.tasks import (
    ClaimedTask,
    claim_one,
    complete,
    fail,
    mark_uncertain,
    reap_expired,
)
from app.utils import utcnow
from app.workers.handlers import (
    ChunkOutcome,
    ChunkOutcomeStatus,
    TaskOutcome,
    TaskOutcomeStatus,
    handle_chunk,
    handle_task,
)
from app.workers.heartbeat import LeaseHeartbeat

TaskHandler = Callable[[Engine, ClaimedTask], TaskOutcome]
ChunkHandler = Callable[[Engine, ClaimedChunk], ChunkOutcome]

logger = logging.getLogger(__name__)
_worker_engine: Engine | None = None


@dataclass(frozen=True, slots=True)
class RunResult:
    kind: Literal["task", "chunk"]
    id: int
    status: str


def get_worker_engine() -> Engine:
    """每个 Worker 进程懒创建 Engine；避免 fork 前共享连接池。"""
    global _worker_engine
    if _worker_engine is None:
        _worker_engine = build_engine()
    return _worker_engine


def reset_worker_engine() -> None:
    """供 Worker 子进程初始化时丢弃继承的旧 Engine。"""
    global _worker_engine
    _worker_engine = None


def _worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def _claim_task(engine: Engine) -> ClaimedTask | None:
    with Session(engine) as session:
        claimed = claim_one(session)
        session.commit()
        return claimed


def _claim_chunk(engine: Engine) -> ClaimedChunk | None:
    with Session(engine) as session:
        claimed = claim_chunk(session)
        session.commit()
        return claimed


def _apply_task_outcome(engine: Engine, claimed: ClaimedTask, outcome: TaskOutcome) -> str:
    if outcome.status is TaskOutcomeStatus.BLOCKED:
        return outcome.status.value
    with Session(engine) as session:
        try:
            if outcome.status is TaskOutcomeStatus.SUCCESS:
                complete(session, claimed.id, claimed.lease_token, claimed.run_epoch)
                session.commit()
                return TaskOutcomeStatus.SUCCESS.value
            if outcome.status is TaskOutcomeStatus.RETRYABLE:
                new_status = fail(
                    session,
                    claimed.id,
                    claimed.lease_token,
                    claimed.run_epoch,
                    error=outcome.error or "task failed",
                    retryable=True,
                )
            elif outcome.status is TaskOutcomeStatus.PERMANENT:
                new_status = fail(
                    session,
                    claimed.id,
                    claimed.lease_token,
                    claimed.run_epoch,
                    error=outcome.error or "task failed permanently",
                    retryable=False,
                )
            elif outcome.status is TaskOutcomeStatus.UNCERTAIN:
                mark_uncertain(
                    session,
                    claimed.id,
                    claimed.lease_token,
                    claimed.run_epoch,
                    error=outcome.error or "task result uncertain",
                )
                session.commit()
                return TaskOutcomeStatus.UNCERTAIN.value
            else:
                raise ValueError(f"unsupported task outcome: {outcome.status}")
            session.commit()
            return new_status.value
        except LeaseLostError:
            session.rollback()
            logger.warning(
                "task lease lost before result",
                extra={
                    "worker_id": _worker_id(),
                    "task_id": claimed.id,
                    "shop_id": claimed.shop_id,
                    "run_epoch": claimed.run_epoch,
                },
            )
            return "LEASE_LOST"
        except Exception:
            session.rollback()
            raise


def _apply_chunk_outcome(engine: Engine, claimed: ClaimedChunk, outcome: ChunkOutcome) -> str:
    with Session(engine) as session:
        try:
            if outcome.status is ChunkOutcomeStatus.SUCCESS:
                job_status = complete_chunk(
                    session,
                    claimed.id,
                    claimed.lease_token,
                    claimed.run_epoch,
                )
                if job_status == JobStatus.SUCCESS:
                    publish_once(session, claimed.job_id)
                session.commit()
                return ChunkOutcomeStatus.SUCCESS.value
            if outcome.status is ChunkOutcomeStatus.RETRYABLE:
                new_status = fail_chunk(
                    session,
                    claimed.id,
                    claimed.lease_token,
                    claimed.run_epoch,
                    error=outcome.error or "chunk failed",
                    retryable=True,
                )
            elif outcome.status is ChunkOutcomeStatus.PERMANENT:
                new_status = fail_chunk(
                    session,
                    claimed.id,
                    claimed.lease_token,
                    claimed.run_epoch,
                    error=outcome.error or "chunk failed permanently",
                    retryable=False,
                )
            else:
                raise ValueError(f"unsupported chunk outcome: {outcome.status}")
            session.commit()
            return new_status.value
        except LeaseLostError:
            session.rollback()
            logger.warning(
                "chunk lease lost before result",
                extra={
                    "worker_id": _worker_id(),
                    "chunk_id": claimed.id,
                    "job_id": claimed.job_id,
                    "run_epoch": claimed.run_epoch,
                },
            )
            return "LEASE_LOST"
        except Exception:
            session.rollback()
            raise


def _process_task(engine: Engine, claimed: ClaimedTask, handler: TaskHandler) -> RunResult:
    logger.info(
        "worker.task.claimed",
        extra={
            "worker_id": _worker_id(),
            "task_id": claimed.id,
            "shop_id": claimed.shop_id,
            "run_epoch": claimed.run_epoch,
            "attempts": claimed.attempts,
        },
    )
    with LeaseHeartbeat(
        engine,
        kind="task",
        work_id=claimed.id,
        lease_token=claimed.lease_token,
        run_epoch=claimed.run_epoch,
    ):
        try:
            outcome = handler(engine, claimed)
        except LeaseLostError:
            logger.warning(
                "task lease lost during handler",
                extra={"task_id": claimed.id, "run_epoch": claimed.run_epoch},
            )
            return RunResult("task", claimed.id, "LEASE_LOST")
        except Exception as exc:
            logger.exception(
                "task handler raised",
                extra={"task_id": claimed.id, "run_epoch": claimed.run_epoch},
            )
            outcome = TaskOutcome(
                TaskOutcomeStatus.UNCERTAIN,
                f"{type(exc).__name__}: {exc}",
            )

    status = _apply_task_outcome(engine, claimed, outcome)
    logger.info(
        "worker.task.result",
        extra={
            "worker_id": _worker_id(),
            "task_id": claimed.id,
            "shop_id": claimed.shop_id,
            "run_epoch": claimed.run_epoch,
            "status": status,
            "error": outcome.error,
        },
    )
    return RunResult("task", claimed.id, status)


def _process_chunk(engine: Engine, claimed: ClaimedChunk, handler: ChunkHandler) -> RunResult:
    logger.info(
        "worker.chunk.claimed",
        extra={
            "worker_id": _worker_id(),
            "chunk_id": claimed.id,
            "job_id": claimed.job_id,
            "run_epoch": claimed.run_epoch,
            "attempts": claimed.attempts,
        },
    )
    with LeaseHeartbeat(
        engine,
        kind="chunk",
        work_id=claimed.id,
        lease_token=claimed.lease_token,
        run_epoch=claimed.run_epoch,
    ):
        try:
            outcome = handler(engine, claimed)
        except LeaseLostError:
            logger.warning(
                "chunk lease lost during handler",
                extra={"chunk_id": claimed.id, "run_epoch": claimed.run_epoch},
            )
            return RunResult("chunk", claimed.id, "LEASE_LOST")
        except Exception as exc:
            logger.exception(
                "chunk handler raised",
                extra={"chunk_id": claimed.id, "run_epoch": claimed.run_epoch},
            )
            outcome = ChunkOutcome(
                ChunkOutcomeStatus.RETRYABLE,
                f"{type(exc).__name__}: {exc}",
            )

    status = _apply_chunk_outcome(engine, claimed, outcome)
    logger.info(
        "worker.chunk.result",
        extra={
            "worker_id": _worker_id(),
            "chunk_id": claimed.id,
            "job_id": claimed.job_id,
            "run_epoch": claimed.run_epoch,
            "status": status,
            "error": outcome.error,
        },
    )
    return RunResult("chunk", claimed.id, status)


def run_once(
    engine: Engine,
    *,
    task_handler: TaskHandler = handle_task,
    chunk_handler: ChunkHandler = handle_chunk,
) -> RunResult | None:
    """最多处理一个 DB task 或 chunk；没有工作时返回 None。"""
    claimed_task = _claim_task(engine)
    if claimed_task is not None:
        return _process_task(engine, claimed_task, task_handler)

    claimed_chunk = _claim_chunk(engine)
    if claimed_chunk is not None:
        return _process_chunk(engine, claimed_chunk, chunk_handler)
    return None


def count_pending_work(engine: Engine) -> tuple[int, int]:
    """统计当前可领取的任务/分片，仅用于 Beat 补发唤醒。"""
    now = utcnow()
    with Session(engine) as session:
        task_count = session.scalar(
            select(func.count())
            .select_from(ShopTaskQueue)
            .where(
                ShopTaskQueue.status.in_(CLAIMABLE_STATUSES),
                ShopTaskQueue.available_at <= now,
                ShopTaskQueue.attempts < ShopTaskQueue.max_attempts,
            )
        )
        chunk_count = session.scalar(
            select(func.count())
            .select_from(SyncJobChunk)
            .where(
                SyncJobChunk.status.in_(CLAIMABLE_CHUNK_STATUSES),
                SyncJobChunk.available_at <= now,
                SyncJobChunk.attempts < SyncJobChunk.max_attempts,
            )
        )
    return int(task_count or 0), int(chunk_count or 0)


def dispatch_wakeups(engine: Engine, *, limit: int = 100) -> int:
    """向 Celery 补发若干唤醒；实际发送失败由 notify 记录。"""
    if limit <= 0:
        raise ValueError("limit 必须大于 0")
    tasks, chunks = count_pending_work(engine)
    total = min(tasks + chunks, limit)
    if total == 0:
        return 0

    from app.workers.notify import notify_work_available

    sent = 0
    for _ in range(total):
        if notify_work_available():
            sent += 1
    return sent


def run_reap_once(
    engine: Engine,
    *,
    now: datetime | None = None,
) -> tuple[int, int]:
    """调用既有 reaper；任务/分片使用各自短事务。"""
    with Session(engine) as session:
        task_count = reap_expired(session, now=now)
        session.commit()
    with Session(engine) as session:
        chunk_count = reap_expired_chunks(session, now=now)
        session.commit()
    return task_count, chunk_count
