"""create webhook events

Revision ID: 7205a818de59
Revises: 99265fe93282
Create Date: 2026-12-19 10:24:24.716242

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7205a818de59"
down_revision: str | Sequence[str] | None = "99265fe93282"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "webhook_events",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("shop_id", sa.BigInteger(), nullable=False),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("event_key", sa.String(length=128), nullable=False),
        sa.Column("event_key_source", sa.String(length=16), nullable=False),
        sa.Column("topic", sa.String(length=64), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("task_id", sa.BigInteger(), nullable=True),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "event_key_source IN ('header', 'body_hash')",
            name="ck_webhook_events_source",
        ),
        sa.CheckConstraint(
            "platform IN ('shopify', 'shopline')",
            name="ck_webhook_events_platform",
        ),
        sa.ForeignKeyConstraint(["shop_id"], ["shops.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["shop_task_queue.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "shop_id",
            "platform",
            "event_key",
            name="uq_webhook_events_key",
        ),
        sa.UniqueConstraint("task_id", name="uq_webhook_events_task"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
    )
    op.create_index(
        "ix_webhook_events_shop_received",
        "webhook_events",
        ["shop_id", "received_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_webhook_events_shop_received", table_name="webhook_events")
    op.drop_table("webhook_events")
