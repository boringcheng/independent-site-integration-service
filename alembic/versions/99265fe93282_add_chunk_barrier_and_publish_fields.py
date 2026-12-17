"""add chunk barrier and publish fields

Revision ID: 99265fe93282
Revises: d2d659bff437
Create Date: 2026-12-17 12:22:13.784391

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "99265fe93282"
down_revision: str | Sequence[str] | None = "d2d659bff437"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "sync_job_chunks",
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("3")),
    )
    op.add_column(
        "sync_job_chunks",
        sa.Column("run_epoch", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "sync_jobs",
        sa.Column("failed_chunks", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column("sync_jobs", sa.Column("published_at", sa.DateTime(), nullable=True))

    # 回填旧数据后移除临时 server_default，保持应用侧默认值语义。
    op.alter_column("sync_job_chunks", "max_attempts", server_default=None)
    op.alter_column("sync_job_chunks", "run_epoch", server_default=None)
    op.alter_column("sync_jobs", "failed_chunks", server_default=None)

    op.drop_index("ix_chunks_status_id", table_name="sync_job_chunks")
    op.create_index(
        "ix_chunks_status_available",
        "sync_job_chunks",
        ["status", "available_at", "id"],
        unique=False,
    )
    op.create_index(
        "ix_chunks_status_lease_expiry",
        "sync_job_chunks",
        ["status", "lease_expires_at"],
        unique=False,
    )

    op.create_unique_constraint("uq_jobs_queue", "sync_jobs", ["queue_id"])
    op.create_check_constraint(
        "ck_sync_jobs_total_chunks",
        "sync_jobs",
        "total_chunks > 0",
    )
    op.drop_constraint("ck_sync_jobs_progress", "sync_jobs", type_="check")
    op.create_check_constraint(
        "ck_sync_jobs_progress",
        "sync_jobs",
        "finished_chunks >= 0 AND failed_chunks >= 0 "
        "AND finished_chunks + failed_chunks <= total_chunks",
    )

    op.create_check_constraint(
        "ck_chunks_lease_state",
        "sync_job_chunks",
        "(status = 'RUNNING' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL "
        "AND run_epoch > 0) "
        "OR (status <> 'RUNNING' AND lease_token IS NULL AND lease_expires_at IS NULL)",
    )
    op.create_check_constraint(
        "ck_chunks_attempt_range",
        "sync_job_chunks",
        "attempts >= 0 AND attempts <= max_attempts",
    )
    op.create_check_constraint(
        "ck_chunks_max_attempts",
        "sync_job_chunks",
        "max_attempts > 0",
    )
    op.create_check_constraint(
        "ck_chunks_run_epoch",
        "sync_job_chunks",
        "run_epoch >= 0",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint("ck_chunks_run_epoch", "sync_job_chunks", type_="check")
    op.drop_constraint("ck_chunks_max_attempts", "sync_job_chunks", type_="check")
    op.drop_constraint("ck_chunks_attempt_range", "sync_job_chunks", type_="check")
    op.drop_constraint("ck_chunks_lease_state", "sync_job_chunks", type_="check")

    op.drop_constraint("ck_sync_jobs_progress", "sync_jobs", type_="check")
    op.create_check_constraint(
        "ck_sync_jobs_progress",
        "sync_jobs",
        "finished_chunks >= 0 AND finished_chunks <= total_chunks",
    )
    op.drop_constraint("ck_sync_jobs_total_chunks", "sync_jobs", type_="check")

    # 外键可能正在使用 uq_jobs_queue 作为索引；直接删唯一约束会报 1553。
    # 先临时移除 queue_id 外键，删完唯一约束后按原名恢复。
    fk_name = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT CONSTRAINT_NAME FROM information_schema.KEY_COLUMN_USAGE "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'sync_jobs' "
                "AND COLUMN_NAME = 'queue_id' AND REFERENCED_TABLE_NAME = 'shop_task_queue'"
            )
        )
        .scalar_one()
    )
    op.drop_constraint(fk_name, "sync_jobs", type_="foreignkey")
    op.drop_constraint("uq_jobs_queue", "sync_jobs", type_="unique")
    op.create_foreign_key(
        fk_name,
        "sync_jobs",
        "shop_task_queue",
        ["queue_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.drop_index("ix_chunks_status_lease_expiry", table_name="sync_job_chunks")
    op.drop_index("ix_chunks_status_available", table_name="sync_job_chunks")
    op.create_index(
        "ix_chunks_status_id",
        "sync_job_chunks",
        ["status", "id"],
        unique=False,
    )

    op.drop_column("sync_jobs", "published_at")
    op.drop_column("sync_jobs", "failed_chunks")
    op.drop_column("sync_job_chunks", "run_epoch")
    op.drop_column("sync_job_chunks", "max_attempts")
