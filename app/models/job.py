"""同步作业与分片。

一个 job 由队列任务创建，内部拆成多个 chunk 并行执行：

- ``finished_chunks`` / ``failed_chunks`` 是 Barrier 的依据：分片进入终态时计数，
  最后一个终态推进作业到 SUCCESS 或 FAILED，并回写任务状态；
- 成功的作业由 ``published_at`` 条件更新保证只获得一次发布权；
- ``sync_job_chunks`` 每片独立领取、独立重试，``UNIQUE(job_id, idx)`` 防止重复分片。

外键策略：
- job -> shops：RESTRICT（删店铺前必须先清作业，和任务表一致）；
- job -> shop_task_queue：SET NULL（队列任务归档清理后，作业历史仍保留）；
- chunk -> sync_jobs：CASCADE（分片离开作业没有意义，且没有生成列依赖）。
"""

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
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.enums import ChunkStatus, JobStatus
from app.models.base import Base
from app.utils import utcnow

JOB_STATUS_VALUES = ", ".join(f"'{status.value}'" for status in JobStatus)
CHUNK_STATUS_VALUES = ", ".join(f"'{status.value}'" for status in ChunkStatus)


class SyncJob(Base):
    __tablename__ = "sync_jobs"
    __table_args__ = (
        CheckConstraint(f"status IN ({JOB_STATUS_VALUES})", name="ck_sync_jobs_status"),
        CheckConstraint("total_chunks > 0", name="ck_sync_jobs_total_chunks"),
        CheckConstraint(
            "finished_chunks >= 0 AND failed_chunks >= 0 "
            "AND finished_chunks + failed_chunks <= total_chunks",
            name="ck_sync_jobs_progress",
        ),
        UniqueConstraint("queue_id", name="uq_jobs_queue"),
        Index("ix_jobs_shop_status", "shop_id", "status"),
        {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_0900_ai_ci"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    shop_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("shops.id", ondelete="RESTRICT"),
        nullable=False,
    )
    queue_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("shop_task_queue.id", ondelete="SET NULL"),
        nullable=True,
    )
    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default=JobStatus.PENDING, nullable=False)

    total_chunks: Mapped[int] = mapped_column(Integer, nullable=False)
    finished_chunks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_chunks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SyncJobChunk(Base):
    __tablename__ = "sync_job_chunks"
    __table_args__ = (
        UniqueConstraint("job_id", "idx", name="uq_chunks_job_idx"),
        CheckConstraint(
            f"status IN ({CHUNK_STATUS_VALUES})",
            name="ck_sync_job_chunks_status",
        ),
        CheckConstraint(
            "(status = 'RUNNING' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND run_epoch > 0) "
            "OR (status <> 'RUNNING' AND lease_token IS NULL AND lease_expires_at IS NULL)",
            name="ck_chunks_lease_state",
        ),
        CheckConstraint(
            "attempts >= 0 AND attempts <= max_attempts",
            name="ck_chunks_attempt_range",
        ),
        CheckConstraint("max_attempts > 0", name="ck_chunks_max_attempts"),
        CheckConstraint("run_epoch >= 0", name="ck_chunks_run_epoch"),
        Index("ix_chunks_status_available", "status", "available_at", "id"),
        Index("ix_chunks_status_lease_expiry", "status", "lease_expires_at"),
        {"mysql_charset": "utf8mb4", "mysql_collate": "utf8mb4_0900_ai_ci"},
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    job_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("sync_jobs.id", ondelete="CASCADE"),
        nullable=False,
    )
    idx: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default=ChunkStatus.PENDING, nullable=False)

    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    available_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    # 分片级租约：worker 崩溃后，过期分片必须能被回收
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    run_epoch: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)

    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )
