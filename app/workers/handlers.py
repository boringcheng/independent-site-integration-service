"""M4-01 默认 handler：模拟平台动作，不访问网络。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.repositories.jobs import ClaimedChunk, create_job_for_task
from app.repositories.tasks import ClaimedTask
from app.repositories.webhooks import get_event

WEBHOOK_TASK_TYPE = "webhook"


class TaskOutcomeStatus(StrEnum):
    SUCCESS = "SUCCESS"
    RETRYABLE = "RETRYABLE"
    PERMANENT = "PERMANENT"
    UNCERTAIN = "UNCERTAIN"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True, slots=True)
class TaskOutcome:
    status: TaskOutcomeStatus
    error: str | None = None


class ChunkOutcomeStatus(StrEnum):
    SUCCESS = "SUCCESS"
    RETRYABLE = "RETRYABLE"
    PERMANENT = "PERMANENT"


@dataclass(frozen=True, slots=True)
class ChunkOutcome:
    status: ChunkOutcomeStatus
    error: str | None = None


def handle_task(engine: Engine, claimed: ClaimedTask) -> TaskOutcome:
    """按 task_type 派发：webhook 读事件，其他任务创建 job。"""
    if claimed.task_type == WEBHOOK_TASK_TYPE:
        return _handle_webhook_task(engine, claimed)
    return _handle_job_task(engine, claimed)


def _handle_webhook_task(engine: Engine, claimed: ClaimedTask) -> TaskOutcome:
    raw_event_id = claimed.payload.get("event_id")
    if isinstance(raw_event_id, bool) or not isinstance(raw_event_id, int) or raw_event_id <= 0:
        return TaskOutcome(
            TaskOutcomeStatus.PERMANENT,
            "webhook task payload.event_id 必须是正整数",
        )

    with Session(engine) as session:
        event = get_event(session, raw_event_id)
    if event is None:
        return TaskOutcome(
            TaskOutcomeStatus.PERMANENT,
            f"webhook event {raw_event_id} not found",
        )
    if event.shop_id != claimed.shop_id:
        return TaskOutcome(
            TaskOutcomeStatus.PERMANENT,
            "webhook event does not belong to task shop",
        )
    if event.task_id != claimed.id:
        return TaskOutcome(
            TaskOutcomeStatus.PERMANENT,
            "webhook event is not linked to task",
        )

    # M4-01 仅模拟平台处理；真实平台适配留给后续切片。
    return TaskOutcome(TaskOutcomeStatus.SUCCESS)


def _handle_job_task(engine: Engine, claimed: ClaimedTask) -> TaskOutcome:
    if not claimed.task_type.strip() or len(claimed.task_type) > 64:
        return TaskOutcome(
            TaskOutcomeStatus.PERMANENT,
            "task_type 必须是 1-64 个字符",
        )
    with Session(engine) as session:
        try:
            create_job_for_task(
                session,
                claimed.id,
                claimed.lease_token,
                claimed.run_epoch,
            )
            session.commit()
        except ValueError as exc:
            session.rollback()
            return TaskOutcome(TaskOutcomeStatus.PERMANENT, str(exc))
        except Exception:
            session.rollback()
            raise
    return TaskOutcome(TaskOutcomeStatus.BLOCKED)


def handle_chunk(engine: Engine, claimed: ClaimedChunk) -> ChunkOutcome:
    """M4-01 模拟分片执行；不访问网络。"""
    del engine, claimed
    return ChunkOutcome(ChunkOutcomeStatus.SUCCESS)
