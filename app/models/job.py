"""同步作业与分片。

一个 job 由队列任务创建，内部拆成多个 chunk 并行执行：

- ``sync_jobs.finished_chunks`` 是 Barrier 的依据：每完成一个分片就 +1，
  最后一个完成者用条件更新把作业推进到 SUCCESS（发布逻辑在 M2）；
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
        CheckConstraint(
            "finished_chunks >= 0 AND finished_chunks <= total_chunks",
            name="ck_sync_jobs_progress",
        ),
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

    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SyncJobChunk(Base):
    __tablename__ = "sync_job_chunks"
    __table_args__ = (
        UniqueConstraint("job_id", "idx", name="uq_chunks_job_idx"),
        CheckConstraint(
            f"status IN ({CHUNK_STATUS_VALUES})",
            name="ck_sync_job_chunks_status",
        ),
        Index("ix_chunks_status_id", "status", "id"),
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
    available_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    # 分片级租约：worker 崩溃后，过期分片必须能被回收
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    payload: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )
