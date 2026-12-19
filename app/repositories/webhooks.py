"""Webhook 事件收据与幂等入队。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.shop import Shop
from app.models.webhook import WebhookEvent
from app.repositories.errors import ShopNotFoundError
from app.repositories.tasks import enqueue
from app.utils import utcnow

PLATFORMS = ("shopify", "shopline")
KEY_SOURCES = ("header", "body_hash")
MAX_EVENT_KEY_LENGTH = 128
MAX_TOPIC_LENGTH = 64
WEBHOOK_TASK_TYPE = "webhook"


@dataclass(frozen=True, slots=True)
class WebhookIngestResult:
    """事件入队结果；duplicate 为 True 时不会创建新任务。"""

    event_id: int
    task_id: int | None
    duplicate: bool


def get_event(session: Session, event_id: int) -> WebhookEvent | None:
    """按主键查询事件收据。"""
    return session.get(WebhookEvent, event_id)


def build_event_key(
    platform_event_id: str | None,
    raw_body: bytes,
) -> tuple[str, str]:
    """优先使用平台事件 ID，缺失/过长时回退到正文哈希。"""
    if platform_event_id is not None:
        candidate = platform_event_id.strip()
        if candidate and len(candidate) <= MAX_EVENT_KEY_LENGTH:
            return candidate, "header"
    return hashlib.sha256(raw_body).hexdigest(), "body_hash"


def _validate(
    *,
    platform: str,
    event_key: str,
    event_key_source: str,
    topic: str,
    payload: dict[str, Any],
) -> None:
    if platform not in PLATFORMS:
        raise ValueError(f"不支持的平台: {platform}")
    if not event_key.strip() or len(event_key) > MAX_EVENT_KEY_LENGTH:
        raise ValueError("event_key 必须是 1-128 个字符")
    if event_key_source not in KEY_SOURCES:
        raise ValueError(f"非法 event_key_source: {event_key_source}")
    if not topic.strip() or len(topic) > MAX_TOPIC_LENGTH:
        raise ValueError("topic 必须是 1-64 个字符")
    if not isinstance(payload, dict):
        raise ValueError("payload 必须是 JSON 对象")


def ingest_webhook(
    session: Session,
    *,
    shop_id: int,
    platform: str,
    event_key: str,
    event_key_source: str,
    topic: str,
    payload: dict[str, Any],
    now: datetime | None = None,
) -> WebhookIngestResult:
    """收下事件并幂等入队；不 commit。

    新事件与任务在同一事务内创建；重复事件返回已有事件/任务，不创建新任务。
    """
    _validate(
        platform=platform,
        event_key=event_key,
        event_key_source=event_key_source,
        topic=topic,
        payload=payload,
    )
    shop = session.get(Shop, shop_id)
    if shop is None:
        raise ShopNotFoundError(f"店铺不存在: {shop_id}")
    if shop.platform != platform:
        raise ValueError(f"平台 {platform} 与店铺平台 {shop.platform} 不一致")

    current = now if now is not None else utcnow()
    event = WebhookEvent(
        shop_id=shop_id,
        platform=platform,
        event_key=event_key,
        event_key_source=event_key_source,
        topic=topic,
        payload=payload,
        received_at=current,
    )
    try:
        with session.begin_nested():
            session.add(event)
            session.flush()
    except IntegrityError:
        existing = session.scalars(
            select(WebhookEvent).where(
                WebhookEvent.shop_id == shop_id,
                WebhookEvent.platform == platform,
                WebhookEvent.event_key == event_key,
            )
        ).one_or_none()
        if existing is None:
            raise
        return WebhookIngestResult(
            event_id=existing.id,
            task_id=existing.task_id,
            duplicate=True,
        )

    task = enqueue(
        session,
        shop_id,
        WEBHOOK_TASK_TYPE,
        payload={
            "event_id": event.id,
            "topic": topic,
            "platform": platform,
        },
    )
    event.task_id = task.id
    session.flush()
    return WebhookIngestResult(
        event_id=event.id,
        task_id=task.id,
        duplicate=False,
    )
