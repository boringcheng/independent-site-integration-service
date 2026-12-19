"""Webhook 事件收据：去重、审计，以及事件到任务的可选关联。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.utils import utcnow


class WebhookEvent(Base):
    __tablename__ = "webhook_events"
    __table_args__ = (
        UniqueConstraint(
            "shop_id",
            "platform",
            "event_key",
            name="uq_webhook_events_key",
        ),
        UniqueConstraint("task_id", name="uq_webhook_events_task"),
        CheckConstraint(
            "platform IN ('shopify', 'shopline')",
            name="ck_webhook_events_platform",
        ),
        CheckConstraint(
            "event_key_source IN ('header', 'body_hash')",
            name="ck_webhook_events_source",
        ),
        Index("ix_webhook_events_shop_received", "shop_id", "received_at"),
        {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_0900_ai_ci"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    shop_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("shops.id", ondelete="RESTRICT"),
        nullable=False,
    )
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    event_key: Mapped[str] = mapped_column(String(128), nullable=False)
    event_key_source: Mapped[str] = mapped_column(String(16), nullable=False)
    topic: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    task_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("shop_task_queue.id", ondelete="SET NULL"),
        nullable=True,
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=utcnow,
        nullable=False,
    )
