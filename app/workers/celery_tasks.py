"""Celery task 定义：只做唤醒/补偿，业务执行权仍由 MySQL claim 决定。"""

from __future__ import annotations

import logging

from app.celery_app import celery_app
from app.workers import runtime

logger = logging.getLogger(__name__)


@celery_app.task(name="m4.worker_run_once")  # type: ignore[untyped-decorator]
def worker_run_once() -> str | None:
    result = runtime.run_once(runtime.get_worker_engine())
    if result is None:
        logger.debug("worker.no_work")
        return None
    logger.info(
        "worker.run_once",
        extra={
            "work_kind": result.kind,
            "work_id": result.id,
            "status": result.status,
        },
    )
    return result.status


@celery_app.task(name="m4.dispatch_pending")  # type: ignore[untyped-decorator]
def dispatch_pending() -> int:
    sent = runtime.dispatch_wakeups(runtime.get_worker_engine())
    logger.info("worker.dispatch_pending", extra={"wakeups": sent})
    return sent


@celery_app.task(name="m4.reap_once")  # type: ignore[untyped-decorator]
def reap_once() -> tuple[int, int]:
    task_count, chunk_count = runtime.run_reap_once(runtime.get_worker_engine())
    logger.info(
        "worker.reap_once",
        extra={"reaped_tasks": task_count, "reaped_chunks": chunk_count},
    )
    return task_count, chunk_count
