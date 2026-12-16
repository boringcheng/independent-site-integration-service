"""add task lease fencing constraints

Revision ID: d2d659bff437
Revises: bc1878ab8ecc
Create Date: 2026-12-16 21:08:09.213453

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d2d659bff437"
down_revision: str | Sequence[str] | None = "bc1878ab8ecc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_check_constraint(
        "ck_task_lease_state",
        "shop_task_queue",
        "(status = 'RUNNING' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL "
        "AND run_epoch > 0) "
        "OR (status <> 'RUNNING' AND lease_token IS NULL AND lease_expires_at IS NULL)",
    )
    op.create_check_constraint(
        "ck_task_attempt_range",
        "shop_task_queue",
        "attempts >= 0 AND attempts <= max_attempts",
    )
    op.create_check_constraint(
        "ck_task_max_attempts",
        "shop_task_queue",
        "max_attempts > 0",
    )
    op.create_check_constraint(
        "ck_task_run_epoch",
        "shop_task_queue",
        "run_epoch >= 0",
    )
    op.create_index(
        "ix_stq_status_lease_expiry",
        "shop_task_queue",
        ["status", "lease_expires_at"],
        unique=False,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_stq_status_lease_expiry", table_name="shop_task_queue")
    op.drop_constraint("ck_task_run_epoch", "shop_task_queue", type_="check")
    op.drop_constraint("ck_task_max_attempts", "shop_task_queue", type_="check")
    op.drop_constraint("ck_task_attempt_range", "shop_task_queue", type_="check")
    op.drop_constraint("ck_task_lease_state", "shop_task_queue", type_="check")
