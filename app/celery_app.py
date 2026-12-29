"""Celery 应用：Worker 执行框架；MySQL 仍是任务调度权威源。"""

from __future__ import annotations

from celery import Celery  # type: ignore[import-untyped]
from celery.signals import worker_process_init  # type: ignore[import-untyped]

from app.config import get_settings
from app.workers import runtime

_settings = get_settings()

celery_app = Celery(
    "independent_site",
    broker=_settings.redis_url,
    imports=("app.workers.celery_tasks",),
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    task_ignore_result=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    timezone="UTC",
    enable_utc=True,
    broker_connection_retry_on_startup=True,
    broker_connection_timeout=2,
    broker_transport_options={"visibility_timeout": 3600},
    beat_schedule={
        "m4-dispatch-pending": {
            "task": "m4.dispatch_pending",
            "schedule": _settings.worker_dispatch_interval_seconds,
        },
        "m4-reap-expired": {
            "task": "m4.reap_once",
            "schedule": _settings.worker_reap_interval_seconds,
        },
    },
)


@worker_process_init.connect  # type: ignore[untyped-decorator]
def _reset_worker_engine(**_: object) -> None:
    """prefork 子进程不要继承父进程的 Engine/连接池。"""
    runtime.reset_worker_engine()
