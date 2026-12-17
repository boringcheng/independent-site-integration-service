"""M3-01 分片领取、Barrier、任务回写与发布测试。"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from app.config import get_settings
from app.enums import ChunkStatus, JobStatus, TaskStatus
from app.models import Base, Shop, ShopTaskQueue
from app.models.job import SyncJob, SyncJobChunk
from app.repositories.jobs import (
    ClaimedChunk,
    claim_chunk,
    complete_chunk,
    create_job,
    create_job_for_task,
    fail_chunk,
    publish_once,
    reap_expired_chunks,
    renew_chunk,
)
from app.repositories.tasks import ClaimedTask, LeaseLostError, claim_one, enqueue
from app.utils import utcnow
from sqlalchemy import text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def schema(engine: Engine) -> Iterator[None]:
    Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)


@pytest.fixture(autouse=True)
def clean_db(engine: Engine, schema: None) -> Iterator[None]:
    with engine.begin() as conn:
        for table in ("sync_job_chunks", "sync_jobs", "shop_task_queue", "shops"):
            conn.execute(text(f"DELETE FROM {table}"))
    yield


def _now() -> datetime:
    return utcnow().replace(microsecond=0)


def _make_shop(engine: Engine) -> int:
    with Session(engine) as session:
        shop = Shop(platform="shopline", domain=f"m3-{uuid4().hex[:10]}.com")
        session.add(shop)
        session.commit()
        return shop.id


def _enqueue_task(
    engine: Engine,
    shop_id: int,
    *,
    payload: dict[str, object] | None = None,
    task_type: str = "inventory_sync",
    max_attempts: int = 3,
) -> int:
    with Session(engine) as session:
        task = enqueue(
            session,
            shop_id,
            task_type,
            payload or {"total_items": 4000, "chunk_size": 2000},
            max_attempts=max_attempts,
        )
        task.available_at = _now() - timedelta(seconds=1)
        session.commit()
        return task.id


def _claim_task(engine: Engine, now: datetime) -> ClaimedTask | None:
    with Session(engine) as session:
        claimed = claim_one(session, now=now)
        session.commit()
        return claimed


def _create_job_for_task(
    engine: Engine,
    claimed: ClaimedTask,
    *,
    now: datetime,
) -> int:
    with Session(engine) as session:
        job = create_job_for_task(
            session,
            claimed.id,
            claimed.lease_token,
            claimed.run_epoch,
            now=now,
        )
        job_id = job.id
        session.commit()
        return job_id


def _create_job(
    engine: Engine,
    shop_id: int,
    *,
    total_items: int,
    chunk_size: int,
    max_attempts: int = 3,
) -> int:
    with Session(engine) as session:
        job = create_job(
            session,
            shop_id,
            job_type="inventory_sync",
            total_items=total_items,
            chunk_size=chunk_size,
            max_attempts=max_attempts,
        )
        job_id = job.id
        session.commit()
        return job_id


def _claim_chunk(engine: Engine, now: datetime | None = None) -> ClaimedChunk | None:
    with Session(engine) as session:
        claimed = claim_chunk(session, now=now)
        session.commit()
        return claimed


def _complete_chunk(
    engine: Engine,
    claimed: ClaimedChunk,
    *,
    now: datetime | None = None,
) -> JobStatus:
    with Session(engine) as session:
        status = complete_chunk(
            session,
            claimed.id,
            claimed.lease_token,
            claimed.run_epoch,
            now=now,
        )
        session.commit()
        return status


def _renew_chunk(
    engine: Engine,
    claimed: ClaimedChunk,
    *,
    now: datetime | None = None,
) -> datetime:
    with Session(engine) as session:
        expires = renew_chunk(
            session,
            claimed.id,
            claimed.lease_token,
            claimed.run_epoch,
            now=now,
        )
        session.commit()
        return expires


def _fail_chunk(
    engine: Engine,
    claimed: ClaimedChunk,
    *,
    error: str,
    retryable: bool = True,
    now: datetime | None = None,
) -> ChunkStatus:
    with Session(engine) as session:
        status = fail_chunk(
            session,
            claimed.id,
            claimed.lease_token,
            claimed.run_epoch,
            error=error,
            retryable=retryable,
            now=now,
        )
        session.commit()
        return status


def _reap_chunks(engine: Engine, *, now: datetime | None = None) -> int:
    with Session(engine) as session:
        count = reap_expired_chunks(session, now=now)
        session.commit()
        return count


def _publish_once(engine: Engine, job_id: int, *, now: datetime | None = None) -> bool:
    with Session(engine) as session:
        published = publish_once(session, job_id, now=now)
        session.commit()
        return published


def _task_row(engine: Engine, task_id: int) -> ShopTaskQueue:
    with Session(engine) as session:
        task = session.get(ShopTaskQueue, task_id)
        assert task is not None
        return task


def _job_row(engine: Engine, job_id: int) -> SyncJob:
    with Session(engine) as session:
        job = session.get(SyncJob, job_id)
        assert job is not None
        return job


def _chunk_row(engine: Engine, chunk_id: int) -> SyncJobChunk:
    with Session(engine) as session:
        chunk = session.get(SyncJobChunk, chunk_id)
        assert chunk is not None
        return chunk


def test_ac_001_create_job_for_task(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    task_id = _enqueue_task(
        engine,
        shop_id,
        payload={"total_items": 4500, "chunk_size": 2000},
    )
    t0 = _now()
    claimed = _claim_task(engine, t0)
    assert claimed is not None

    job_id = _create_job_for_task(engine, claimed, now=t0)
    job = _job_row(engine, job_id)
    with Session(engine) as session:
        chunks = (
            session.query(SyncJobChunk)
            .filter(SyncJobChunk.job_id == job_id)
            .order_by(SyncJobChunk.idx.asc())
            .all()
        )
    task = _task_row(engine, task_id)
    assert job.status == JobStatus.RUNNING
    assert job.job_type == "inventory_sync"
    assert job.queue_id == task_id
    assert job.total_chunks == 3
    assert job.finished_chunks == 0
    assert job.failed_chunks == 0
    assert job.published_at is None
    assert [chunk.idx for chunk in chunks] == [0, 1, 2]
    assert all(chunk.status == ChunkStatus.PENDING for chunk in chunks)
    assert all(chunk.run_epoch == 0 for chunk in chunks)
    assert all(chunk.max_attempts == 3 for chunk in chunks)
    assert task.status == TaskStatus.BLOCKED
    assert task.lease_token is None
    assert task.lease_expires_at is None
    assert task.run_epoch == claimed.run_epoch
    assert task.attempts == 1


def test_ac_001_invalid_payload_keeps_task_running(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    task_id = _enqueue_task(
        engine,
        shop_id,
        payload={"total_items": 0, "chunk_size": 2000},
    )
    t0 = _now()
    claimed = _claim_task(engine, t0)
    assert claimed is not None

    with Session(engine) as session, pytest.raises(ValueError):
        create_job_for_task(
            session,
            claimed.id,
            claimed.lease_token,
            claimed.run_epoch,
            now=t0,
        )
    assert _task_row(engine, task_id).status == TaskStatus.RUNNING


def test_ac_002_one_job_per_task(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    task_id = _enqueue_task(engine, shop_id)
    t0 = _now()
    claimed = _claim_task(engine, t0)
    assert claimed is not None
    _create_job_for_task(engine, claimed, now=t0)

    with Session(engine) as session, pytest.raises(IntegrityError):
        session.add(
            SyncJob(
                shop_id=shop_id,
                queue_id=task_id,
                job_type="inventory_sync",
                status=JobStatus.RUNNING,
                total_chunks=1,
            )
        )
        session.flush()
    assert _task_row(engine, task_id).status == TaskStatus.BLOCKED


@pytest.mark.parametrize("status", [JobStatus.FAILED, JobStatus.SUCCESS])
def test_ac_003_chunk_claim_requires_running_job(
    engine: Engine,
    schema: None,
    status: JobStatus,
) -> None:
    shop_id = _make_shop(engine)
    job_id = _create_job(engine, shop_id, total_items=4000, chunk_size=2000)
    with Session(engine) as session:
        job = session.get(SyncJob, job_id)
        assert job is not None
        job.status = status
        session.commit()

    assert _claim_chunk(engine, now=_now() + timedelta(seconds=1)) is None


def test_ac_004_chunk_claim_fields(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    job_id = _create_job(engine, shop_id, total_items=4000, chunk_size=2000)
    t0 = _now() + timedelta(seconds=1)
    claimed = _claim_chunk(engine, now=t0)
    assert claimed is not None
    settings = get_settings()
    assert claimed.job_id == job_id
    assert claimed.lease_token
    assert len(claimed.lease_token) == 32
    assert claimed.lease_expires_at == t0 + timedelta(seconds=settings.lease_seconds)
    assert claimed.run_epoch == 1
    assert claimed.attempts == 1
    assert claimed.max_attempts == 3

    chunk = _chunk_row(engine, claimed.id)
    assert chunk.status == ChunkStatus.RUNNING
    assert chunk.lease_token == claimed.lease_token
    assert chunk.lease_expires_at == claimed.lease_expires_at
    assert chunk.run_epoch == 1
    assert chunk.attempts == 1


@pytest.mark.concurrency
def test_ac_005_concurrent_chunk_claim(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    job_id = _create_job(engine, shop_id, total_items=6000, chunk_size=2000)
    t0 = _now() + timedelta(seconds=1)
    barrier = threading.Barrier(2)
    locked = threading.Event()
    release = threading.Event()

    def hold_and_claim() -> ClaimedChunk | None:
        with Session(engine) as session:
            barrier.wait(timeout=5)
            claimed = claim_chunk(session, now=t0)
            locked.set()
            release.wait(timeout=5)
            session.commit()
            return claimed

    def claim_while_locked() -> ClaimedChunk | None:
        barrier.wait(timeout=5)
        assert locked.wait(timeout=5)
        with Session(engine) as session:
            claimed = claim_chunk(session, now=t0)
            session.commit()
        release.set()
        return claimed

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(hold_and_claim)
        second = pool.submit(claim_while_locked)
        results = [first.result(timeout=10), second.result(timeout=10)]

    claimed = [item for item in results if item is not None]
    assert len(claimed) == 2
    assert len({item.id for item in claimed}) == 2
    assert all(item.job_id == job_id for item in claimed)
    with Session(engine) as session:
        chunks = (
            session.query(SyncJobChunk)
            .filter(SyncJobChunk.job_id == job_id)
            .order_by(SyncJobChunk.idx.asc())
            .all()
        )
        assert [chunk.status for chunk in chunks].count(ChunkStatus.RUNNING) == 2


def test_ac_006_partial_barrier(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    job_id = _create_job(engine, shop_id, total_items=6000, chunk_size=2000)
    t0 = _now() + timedelta(seconds=1)
    claimed = _claim_chunk(engine, now=t0)
    assert claimed is not None

    status = _complete_chunk(engine, claimed, now=t0 + timedelta(seconds=1))
    assert status == JobStatus.RUNNING
    job = _job_row(engine, job_id)
    assert job.finished_chunks == 1
    assert job.failed_chunks == 0
    assert job.status == JobStatus.RUNNING
    assert job.finished_at is None


def test_ac_007_barrier_and_publish_once(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    task_id = _enqueue_task(
        engine,
        shop_id,
        payload={"total_items": 4000, "chunk_size": 2000},
    )
    t0 = _now()
    claimed_task = _claim_task(engine, t0)
    assert claimed_task is not None
    job_id = _create_job_for_task(engine, claimed_task, now=t0)

    first = _claim_chunk(engine, now=t0 + timedelta(seconds=1))
    second = _claim_chunk(engine, now=t0 + timedelta(seconds=1))
    assert first is not None
    assert second is not None
    assert _complete_chunk(engine, first, now=t0 + timedelta(seconds=2)) == JobStatus.RUNNING
    assert _complete_chunk(engine, second, now=t0 + timedelta(seconds=3)) == JobStatus.SUCCESS

    job = _job_row(engine, job_id)
    assert job.status == JobStatus.SUCCESS
    assert job.finished_chunks == 2
    assert job.failed_chunks == 0
    assert job.finished_at is not None
    task = _task_row(engine, task_id)
    assert task.status == TaskStatus.SUCCESS
    assert task.lease_token is None
    assert _publish_once(engine, job_id, now=t0 + timedelta(seconds=4)) is True
    assert _publish_once(engine, job_id, now=t0 + timedelta(seconds=5)) is False
    assert _job_row(engine, job_id).published_at is not None


def test_ac_008_failed_job(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    task_id = _enqueue_task(
        engine,
        shop_id,
        payload={"total_items": 4000, "chunk_size": 2000},
    )
    t0 = _now()
    claimed_task = _claim_task(engine, t0)
    assert claimed_task is not None
    job_id = _create_job_for_task(engine, claimed_task, now=t0)

    first = _claim_chunk(engine, now=t0 + timedelta(seconds=1))
    second = _claim_chunk(engine, now=t0 + timedelta(seconds=1))
    assert first is not None
    assert second is not None
    assert (
        _fail_chunk(engine, first, error="bad", retryable=False, now=t0 + timedelta(seconds=2))
        == ChunkStatus.FAILED
    )
    job = _job_row(engine, job_id)
    assert job.failed_chunks == 1
    assert job.status == JobStatus.RUNNING
    assert _task_row(engine, task_id).status == TaskStatus.BLOCKED

    _fail_chunk(engine, second, error="bad", retryable=False, now=t0 + timedelta(seconds=3))
    job = _job_row(engine, job_id)
    assert job.status == JobStatus.FAILED
    assert job.failed_chunks == 2
    assert _task_row(engine, task_id).status == TaskStatus.FAILED
    assert _publish_once(engine, job_id, now=t0 + timedelta(seconds=4)) is False


def test_ac_009_chunk_retry_and_exhaust(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    job_id = _create_job(engine, shop_id, total_items=2000, chunk_size=2000, max_attempts=2)
    t0 = _now() + timedelta(seconds=1)
    settings = get_settings()
    claimed = _claim_chunk(engine, now=t0)
    assert claimed is not None

    status = _fail_chunk(
        engine,
        claimed,
        error="temporary",
        retryable=True,
        now=t0 + timedelta(seconds=1),
    )
    assert status == ChunkStatus.RETRY_WAIT
    chunk = _chunk_row(engine, claimed.id)
    assert chunk.available_at == t0 + timedelta(seconds=1 + settings.retry_base_seconds)
    job = _job_row(engine, job_id)
    assert job.failed_chunks == 0
    assert job.status == JobStatus.RUNNING
    assert _claim_chunk(engine, now=t0 + timedelta(seconds=2)) is None

    second = _claim_chunk(
        engine,
        now=t0 + timedelta(seconds=1 + settings.retry_base_seconds + 1),
    )
    assert second is not None
    assert second.attempts == 2
    status = _fail_chunk(
        engine,
        second,
        error="still bad",
        retryable=True,
        now=t0 + timedelta(seconds=40),
    )
    assert status == ChunkStatus.FAILED
    job = _job_row(engine, job_id)
    assert job.failed_chunks == 1
    assert job.status == JobStatus.FAILED


def test_ac_010_chunk_reap(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    job_id = _create_job(engine, shop_id, total_items=2000, chunk_size=2000, max_attempts=2)
    t0 = _now() + timedelta(seconds=1)
    settings = get_settings()
    claimed = _claim_chunk(engine, now=t0)
    assert claimed is not None

    assert _reap_chunks(engine, now=t0 + timedelta(seconds=settings.lease_seconds + 1)) == 0
    reap_now = t0 + timedelta(seconds=settings.lease_seconds + 1 + settings.lease_grace_seconds)
    assert _reap_chunks(engine, now=reap_now) == 1
    chunk = _chunk_row(engine, claimed.id)
    assert chunk.status == ChunkStatus.RETRY_WAIT
    assert chunk.lease_token is None
    assert chunk.available_at == reap_now + timedelta(seconds=settings.retry_base_seconds)
    job = _job_row(engine, job_id)
    assert job.failed_chunks == 0
    assert job.status == JobStatus.RUNNING
    with pytest.raises(LeaseLostError):
        _complete_chunk(engine, claimed, now=reap_now + timedelta(seconds=1))

    second_claim_time = reap_now + timedelta(seconds=settings.retry_base_seconds + 1)
    second = _claim_chunk(engine, now=second_claim_time)
    assert second is not None
    assert second.attempts == 2
    second_reap = second_claim_time + timedelta(
        seconds=settings.lease_seconds + 1 + settings.lease_grace_seconds
    )
    assert _reap_chunks(engine, now=second_reap) == 1
    chunk = _chunk_row(engine, claimed.id)
    assert chunk.status == ChunkStatus.FAILED
    job = _job_row(engine, job_id)
    assert job.failed_chunks == 1
    assert job.status == JobStatus.FAILED


def test_ac_011_stale_chunk_token(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    _create_job(engine, shop_id, total_items=2000, chunk_size=2000)
    t0 = _now() + timedelta(seconds=1)
    claimed = _claim_chunk(engine, now=t0)
    assert claimed is not None
    with Session(engine) as session:
        session.execute(
            update(SyncJobChunk)
            .where(SyncJobChunk.id == claimed.id)
            .values(
                lease_token="new-token",
                run_epoch=claimed.run_epoch + 1,
                lease_expires_at=t0 + timedelta(seconds=60),
            )
        )
        session.commit()

    with pytest.raises(LeaseLostError):
        _renew_chunk(engine, claimed, now=t0 + timedelta(seconds=1))
    with pytest.raises(LeaseLostError):
        _complete_chunk(engine, claimed, now=t0 + timedelta(seconds=1))
    with pytest.raises(LeaseLostError):
        _fail_chunk(engine, claimed, error="old", now=t0 + timedelta(seconds=1))
    assert _chunk_row(engine, claimed.id).status == ChunkStatus.RUNNING


def test_ac_012_chunk_checks(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    job_id = _create_job(engine, shop_id, total_items=2000, chunk_size=2000)
    cases = [
        ({"idx": 1, "status": ChunkStatus.RUNNING}, "ck_chunks_lease_state"),
        ({"idx": 2, "attempts": 4, "max_attempts": 3}, "ck_chunks_attempt_range"),
        ({"idx": 3, "attempts": 0, "max_attempts": 0}, "ck_chunks_max_attempts"),
        ({"idx": 4, "run_epoch": -1}, "ck_chunks_run_epoch"),
    ]
    for values, name in cases:
        with Session(engine) as session, pytest.raises(DBAPIError) as excinfo:
            session.add(SyncJobChunk(job_id=job_id, **values))
            session.flush()
        assert name in str(excinfo.value)


def test_ac_013_task_blocked_until_job_done(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    task1_id = _enqueue_task(
        engine,
        shop_id,
        payload={"total_items": 4000, "chunk_size": 2000},
    )
    task2_id = _enqueue_task(
        engine,
        shop_id,
        payload={"total_items": 2000, "chunk_size": 2000},
    )
    t0 = _now()
    claimed_task = _claim_task(engine, t0)
    assert claimed_task is not None
    assert claimed_task.id == task1_id
    _create_job_for_task(engine, claimed_task, now=t0)
    assert _task_row(engine, task1_id).status == TaskStatus.BLOCKED
    assert _claim_task(engine, t0 + timedelta(seconds=1)) is None

    first = _claim_chunk(engine, now=t0 + timedelta(seconds=1))
    second = _claim_chunk(engine, now=t0 + timedelta(seconds=1))
    assert first is not None
    assert second is not None
    _complete_chunk(engine, first, now=t0 + timedelta(seconds=2))
    _complete_chunk(engine, second, now=t0 + timedelta(seconds=2))
    assert _task_row(engine, task1_id).status == TaskStatus.SUCCESS

    next_task = _claim_task(engine, t0 + timedelta(seconds=3))
    assert next_task is not None
    assert next_task.id == task2_id


def test_ac_014_publish_requires_success(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    job_id = _create_job(engine, shop_id, total_items=2000, chunk_size=2000)
    assert _publish_once(engine, job_id, now=_now()) is False
    assert _publish_once(engine, job_id + 999999, now=_now()) is False

    claimed = _claim_chunk(engine, now=_now() + timedelta(seconds=1))
    assert claimed is not None
    _complete_chunk(engine, claimed, now=_now() + timedelta(seconds=2))
    assert _publish_once(engine, job_id, now=_now() + timedelta(seconds=3)) is True
    assert _publish_once(engine, job_id, now=_now() + timedelta(seconds=4)) is False
