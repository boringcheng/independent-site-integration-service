"""提交后的 Celery 唤醒；尽力而为，不错误地回滚 DB 事务。"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def notify_work_available() -> bool:
    """发送一次通用唤醒；失败只记录，由 Beat 补偿。"""
    try:
        from app.workers.celery_tasks import worker_run_once

        worker_run_once.apply_async(retry=False)
    except Exception:
        logger.exception("failed to publish worker wakeup")
        return False
    return True
