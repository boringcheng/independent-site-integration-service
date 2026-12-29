"""M4-01 Celery Worker 运行时测试。"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
import redis
from app.celery_app import celery_app
from app.config import get_settings
from app.enums import ChunkStatus, JobStatus, TaskStatus
from app.models import Base, Shop, ShopTaskQueue, SyncJob, SyncJobChunk
from app.repositories.jobs import claim_chunk, create_job
from app.repositories.tasks import ClaimedTask, claim_one, enqueue
from app.repositories.webhooks import ingest_webhook
from app.utils import utcnow
from app.workers import runtime
from app.workers.celery_tasks import dispatch_pending, reap_once, worker_run_once
from app.workers.handlers import (
    ChunkOutcome,
    ChunkOutcomeStatus,
    TaskOutcome,
    TaskOutcomeStatus,
)
from app.workers.runtime import dispatch_wakeups, run_once
from sqlalchemy import func, select, text, update
from sqlalchemy.engine import Engine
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
        for table in ("sync_job_chunks", "sync_jobs", "webhook_events", "shop_task_queue", "shops"):
            conn.execute(text(f"DELETE FROM {table}"))
    yield


@pytest.fixture
def redis_client() -> Iterator[redis.Redis]:
    client = redis.Redis.from_url(
        get_settings().redis_url,
        socket_connect_timeout=2,
        socket_timeout=2,
    )
    try:
        client.ping()
    except Exception as exc:
        client.close()
        if os.getenv("REQUIRE_REDIS") == "1":
            pytest.fail(f"Redis 不可用（REQUIRE_REDIS=1）: {exc}")
        pytest.skip(f"Redis 不可用，跳过 broker 测试: {exc}")
    yield client
    client.close()


@dataclass(frozen=True)
class _Shop:
    id: int
    platform: str
    domain: str


def _make_shop(engine: Engine, *, platform: str = "shopify") -> _Shop:
    domain = f"worker-{uuid4().hex[:10]}.com"
    with Session(engine) as session:
        shop = Shop(platform=platform, domain=domain)
        session.add(shop)
        session.commit()
        shop_id = shop.id
    return _Shop(id=shop_id, platform=platform, domain=domain)


def _enqueue_task(
    engine: Engine,
    shop_id: int,
    *,
    task_type: str = "inventory_sync",
    payload: dict[str, object] | None = None,
    max_attempts: int = 3,
) -> int:
    with Session(engine) as session:
        task = enqueue(
            session,
            shop_id,
            task_type,
            payload if payload is not None else {"total_items": 4000, "chunk_size": 2000},
            max_attempts=max_attempts,
        )
        # MySQL DATETIME 不带小数秒，默认 utcnow 可能被进位到未来 <1 秒；
        # 测试里直接设为已到期，避免无意义的等待。
        task.available_at = utcnow() - timedelta(seconds=1)
        task_id = task.id
        session.commit()
    return task_id


def _make_webhook_task(engine: Engine, shop: _Shop) -> int:
    with Session(engine) as session:
        result = ingest_webhook(
            session,
            shop_id=shop.id,
            platform=shop.platform,
            event_key=f"evt-{uuid4().hex}",
            event_key_source="header",
            topic="products/update",
            payload={"id": 1, "resource": "product"},
        )
        assert result.task_id is not None
        task = session.get(ShopTaskQueue, result.task_id)
        assert task is not None
        task.available_at = utcnow() - timedelta(seconds=1)
        session.commit()
        return result.task_id


def _task(engine: Engine, task_id: int) -> ShopTaskQueue:
    with Session(engine) as session:
        task = session.get(ShopTaskQueue, task_id)
        assert task is not None
        return task


def _job(engine: Engine, job_id: int) -> SyncJob:
    with Session(engine) as session:
        job = session.get(SyncJob, job_id)
        assert job is not None
        return job


def _chunk(engine: Engine, chunk_id: int) -> SyncJobChunk:
    with Session(engine) as session:
        chunk = session.get(SyncJobChunk, chunk_id)
        assert chunk is not None
        return chunk


def _count_jobs(engine: Engine) -> int:
    with Session(engine) as session:
        count = session.scalar(select(func.count()).select_from(SyncJob))
        return int(count or 0)


def _job_for_task(engine: Engine, task_id: int) -> SyncJob:
    with Session(engine) as session:
        job = session.scalars(select(SyncJob).where(SyncJob.queue_id == task_id)).one()
        return job


def _make_chunks_ready(engine: Engine, job_id: int) -> None:
    with Session(engine) as session:
        session.execute(
            update(SyncJobChunk)
            .where(SyncJobChunk.job_id == job_id)
            .values(available_at=utcnow() - timedelta(seconds=1))
        )
        session.commit()


def test_ac_001_celery_app_configured() -> None:
    assert celery_app.conf.broker_url == get_settings().redis_url
    assert celery_app.conf.task_ignore_result is True
    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.worker_prefetch_multiplier == 1
    scheduled = {entry["task"] for entry in celery_app.conf.beat_schedule.values()}
    assert "m4.dispatch_pending" in scheduled
    assert "m4.reap_once" in scheduled
    assert "m4.worker_run_once" in celery_app.tasks
    assert "m4.dispatch_pending" in celery_app.tasks
    assert "m4.reap_once" in celery_app.tasks


def test_ac_002_worker_run_once_webhook_task(
    engine: Engine, schema: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = _make_shop(engine)
    task_id = _make_webhook_task(engine, shop)
    monkeypatch.setattr(runtime, "get_worker_engine", lambda: engine)

    worker_run_once.run()

    assert _task(engine, task_id).status == TaskStatus.SUCCESS
    assert _count_jobs(engine) == 0


def test_ac_003_worker_run_once_job_task_and_chunks(
    engine: Engine, schema: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = _make_shop(engine)
    task_id = _enqueue_task(
        engine,
        shop.id,
        payload={"total_items": 4500, "chunk_size": 2000},
    )
    monkeypatch.setattr(runtime, "get_worker_engine", lambda: engine)

    worker_run_once.run()
    task = _task(engine, task_id)
    assert task.status == TaskStatus.BLOCKED
    job = _job_for_task(engine, task_id)
    assert job.total_chunks == 3
    assert job.status == JobStatus.RUNNING
    _make_chunks_ready(engine, job.id)

    for _ in range(3):
        worker_run_once.run()

    assert _task(engine, task_id).status == TaskStatus.SUCCESS
    job = _job(engine, job.id)
    assert job.status == JobStatus.SUCCESS
    assert job.published_at is not None


def test_ac_004_failure_outcomes(engine: Engine, schema: None) -> None:
    shops = [_make_shop(engine) for _ in range(3)]
    task_ids = [_enqueue_task(engine, shop.id) for shop in shops]
    handlers = [
        lambda _engine, _claimed: TaskOutcome(TaskOutcomeStatus.RETRYABLE, "transient"),
        lambda _engine, _claimed: TaskOutcome(TaskOutcomeStatus.PERMANENT, "bad input"),
        lambda _engine, _claimed: TaskOutcome(TaskOutcomeStatus.UNCERTAIN, "unknown result"),
    ]
    expected = [TaskStatus.RETRY_WAIT, TaskStatus.FAILED, TaskStatus.UNCERTAIN]
    for task_id, handler, expected_status in zip(task_ids, handlers, expected, strict=True):
        result = run_once(engine, task_handler=handler)
        assert result is not None
        assert _task(engine, task_id).status == expected_status


def test_ac_004_chunk_failure(engine: Engine, schema: None) -> None:
    shop = _make_shop(engine)
    with Session(engine) as session:
        job = create_job(
            session,
            shop.id,
            job_type="inventory_sync",
            total_items=4000,
            chunk_size=2000,
        )
        job_id = job.id
        session.commit()
    _make_chunks_ready(engine, job_id)

    result = run_once(
        engine,
        chunk_handler=lambda _engine, _claimed: ChunkOutcome(
            ChunkOutcomeStatus.RETRYABLE, "chunk transient"
        ),
    )
    assert result is not None
    assert result.kind == "chunk"
    with Session(engine) as session:
        chunk = session.scalars(
            select(SyncJobChunk).where(SyncJobChunk.job_id == job_id).order_by(SyncJobChunk.idx)
        ).first()
        assert chunk is not None
        assert chunk.status == ChunkStatus.RETRY_WAIT
        assert chunk.attempts == 1
    assert _job(engine, job_id).status == JobStatus.RUNNING


def test_ac_006_beat_dispatch_pending_recovers(
    engine: Engine, schema: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = _make_shop(engine)
    _enqueue_task(engine, shop.id)
    _enqueue_task(engine, shop.id)
    with Session(engine) as session:
        job = create_job(
            session,
            shop.id,
            job_type="inventory_sync",
            total_items=4000,
            chunk_size=2000,
        )
        job_id = job.id
        session.commit()
    _make_chunks_ready(engine, job_id)

    calls: list[int] = []
    monkeypatch.setattr(
        "app.workers.notify.notify_work_available",
        lambda: calls.append(1) or True,
    )
    wakeups = dispatch_wakeups(engine)
    assert wakeups == 4
    assert len(calls) == 4
    assert dispatch_pending.name == "m4.dispatch_pending"


def test_ac_007_heartbeat_extends_lease(
    engine: Engine, schema: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "lease_seconds", 1)
    shop = _make_shop(engine)
    task_id = _enqueue_task(engine, shop.id)
    observed: dict[str, datetime] = {}

    def slow_handler(current_engine: Engine, claimed: ClaimedTask) -> TaskOutcome:
        time.sleep(1.0)
        with Session(current_engine) as session:
            task = session.get(ShopTaskQueue, task_id)
            assert task is not None
            observed["lease_after"] = task.lease_expires_at
        observed["lease_before"] = claimed.lease_expires_at
        return TaskOutcome(TaskOutcomeStatus.SUCCESS)

    result = run_once(engine, task_handler=slow_handler)
    assert result is not None
    assert result.status == "SUCCESS"
    assert observed["lease_after"] > observed["lease_before"]
    assert _task(engine, task_id).status == TaskStatus.SUCCESS


def test_ac_008_reap_once_recovers(
    engine: Engine, schema: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    shop = _make_shop(engine)
    task_id = _enqueue_task(engine, shop.id)
    with Session(engine) as session:
        claimed_task = claim_one(session)
        assert claimed_task is not None
        job = create_job(
            session,
            shop.id,
            job_type="inventory_sync",
            total_items=4000,
            chunk_size=2000,
        )
        job_id = job.id
        session.commit()
    _make_chunks_ready(engine, job_id)
    with Session(engine) as session:
        claimed_chunk = claim_chunk(session)
        assert claimed_chunk is not None
        chunk_id = claimed_chunk.id
        session.commit()

    expired_at = utcnow() - timedelta(seconds=60)
    with Session(engine) as session:
        task = session.get(ShopTaskQueue, task_id)
        chunk = session.get(SyncJobChunk, chunk_id)
        assert task is not None and chunk is not None
        task.lease_expires_at = expired_at
        chunk.lease_expires_at = expired_at
        session.commit()

    monkeypatch.setattr(runtime, "get_worker_engine", lambda: engine)
    counts = reap_once.run()

    assert counts == (1, 1)
    assert _task(engine, task_id).status == TaskStatus.RETRY_WAIT
    assert _chunk(engine, chunk_id).status == ChunkStatus.RETRY_WAIT
    assert _job(engine, job_id).status == JobStatus.RUNNING


def test_ac_009_celery_broker_roundtrip(redis_client: redis.Redis) -> None:
    queue = f"m4-test-{uuid4().hex}"
    worker_run_once.apply_async(queue=queue, ignore_result=True)
    keys: list[bytes] = []
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        keys = list(redis_client.keys(f"*{queue}*"))
        if keys:
            break
        time.sleep(0.1)
    try:
        assert keys
    finally:
        if keys:
            redis_client.delete(*keys)


def test_ac_010_invalid_job_payload_fails(engine: Engine, schema: None) -> None:
    shop = _make_shop(engine)
    task_id = _enqueue_task(
        engine,
        shop.id,
        payload={"total_items": 0, "chunk_size": 2000},
    )

    result = run_once(engine)

    assert result is not None
    task = _task(engine, task_id)
    assert task.status == TaskStatus.FAILED
    assert task.last_error is not None
    assert "total_items" in task.last_error
    assert _count_jobs(engine) == 0


def test_ac_010_invalid_task_type_fails(engine: Engine, schema: None) -> None:
    shop = _make_shop(engine)
    task_id = _enqueue_task(engine, shop.id, task_type="")

    result = run_once(engine)

    assert result is not None
    task = _task(engine, task_id)
    assert task.status == TaskStatus.FAILED
    assert task.last_error is not None
    assert "task_type" in task.last_error
    assert _count_jobs(engine) == 0
