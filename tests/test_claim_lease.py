"""M2 任务领取、租约、Fencing 与回收测试。"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from app.config import get_settings
from app.enums import TaskStatus
from app.models import Base, Shop, ShopTaskQueue
from app.repositories.tasks import (
    ClaimedTask,
    LeaseLostError,
    claim_one,
    complete,
    enqueue,
    fail,
    mark_uncertain,
    reap_expired,
    renew,
)
from app.utils import utcnow
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError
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
        shop = Shop(platform="shopline", domain=f"m2-{uuid4().hex[:10]}.com")
        session.add(shop)
        session.commit()
        return shop.id


def _enqueue(
    engine: Engine,
    shop_id: int,
    *,
    task_type: str = "sync_inventory",
    max_attempts: int = 3,
    delay_seconds: float = 0.0,
) -> int:
    with Session(engine) as session:
        task = enqueue(
            session,
            shop_id,
            task_type,
            max_attempts=max_attempts,
            delay_seconds=delay_seconds,
        )
        # 测试夹具让任务立即可领取，避免 DATETIME 截断导致的秒级竞态。
        task.available_at = _now() - timedelta(seconds=1)
        session.commit()
        return task.id


def _add_task(
    engine: Engine,
    shop_id: int,
    *,
    task_type: str = "sync_inventory",
    status: TaskStatus = TaskStatus.PENDING,
    available_at: datetime | None = None,
    attempts: int = 0,
    max_attempts: int = 3,
    lease_token: str | None = None,
    lease_expires_at: datetime | None = None,
    run_epoch: int = 0,
) -> int:
    with Session(engine) as session:
        task = ShopTaskQueue(
            shop_id=shop_id,
            task_type=task_type,
            status=status,
            available_at=available_at or _now(),
            attempts=attempts,
            max_attempts=max_attempts,
            lease_token=lease_token,
            lease_expires_at=lease_expires_at,
            run_epoch=run_epoch,
        )
        session.add(task)
        session.commit()
        return task.id


def _claim(engine: Engine, now: datetime | None = None) -> ClaimedTask | None:
    with Session(engine) as session:
        claimed = claim_one(session, now=now)
        session.commit()
        return claimed


def _task(engine: Engine, task_id: int) -> ShopTaskQueue:
    with Session(engine) as session:
        task = session.get(ShopTaskQueue, task_id)
        assert task is not None
        return task


def _complete(engine: Engine, claimed: ClaimedTask, *, now: datetime | None = None) -> None:
    with Session(engine) as session:
        complete(session, claimed.id, claimed.lease_token, claimed.run_epoch, now=now)
        session.commit()


def _renew(
    engine: Engine,
    claimed: ClaimedTask,
    *,
    now: datetime | None = None,
    lease_token: str | None = None,
    run_epoch: int | None = None,
) -> datetime:
    with Session(engine) as session:
        expires = renew(
            session,
            claimed.id,
            lease_token or claimed.lease_token,
            run_epoch if run_epoch is not None else claimed.run_epoch,
            now=now,
        )
        session.commit()
        return expires


def _fail(
    engine: Engine,
    claimed: ClaimedTask,
    *,
    error: str,
    retryable: bool = True,
    now: datetime | None = None,
) -> TaskStatus:
    with Session(engine) as session:
        status = fail(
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


def _mark_uncertain(
    engine: Engine,
    claimed: ClaimedTask,
    *,
    error: str,
    now: datetime | None = None,
) -> None:
    with Session(engine) as session:
        mark_uncertain(
            session,
            claimed.id,
            claimed.lease_token,
            claimed.run_epoch,
            error=error,
            now=now,
        )
        session.commit()


def _reap(engine: Engine, *, now: datetime | None = None) -> int:
    with Session(engine) as session:
        count = reap_expired(session, now=now)
        session.commit()
        return count


def test_ac_001_claim_head_only(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    first_id = _enqueue(engine, shop_id, task_type="first")
    second_id = _enqueue(engine, shop_id, task_type="second")
    t0 = _now()

    first = _claim(engine, now=t0)
    assert first is not None
    assert first.id == first_id
    assert _claim(engine, now=t0) is None
    assert _task(engine, second_id).status == TaskStatus.PENDING

    _complete(engine, first, now=t0 + timedelta(seconds=1))
    second = _claim(engine, now=t0 + timedelta(seconds=2))
    assert second is not None
    assert second.id == second_id


def test_ac_002_future_head_blocks_later(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    t0 = _now()
    _add_task(engine, shop_id, task_type="head", available_at=t0 + timedelta(seconds=60))
    _add_task(engine, shop_id, task_type="later", available_at=t0)

    assert _claim(engine, now=t0) is None
    claimed = _claim(engine, now=t0 + timedelta(seconds=61))
    assert claimed is not None
    assert claimed.task_type == "head"


@pytest.mark.parametrize(
    ("head_status", "available_offset"),
    [
        (TaskStatus.BLOCKED, 0),
        (TaskStatus.UNCERTAIN, 0),
        (TaskStatus.RETRY_WAIT, 60),
    ],
)
def test_ac_003_non_claimable_head_blocks_later(
    engine: Engine,
    schema: None,
    head_status: TaskStatus,
    available_offset: int,
) -> None:
    shop_id = _make_shop(engine)
    t0 = _now()
    _add_task(
        engine,
        shop_id,
        task_type="head",
        status=head_status,
        available_at=t0 + timedelta(seconds=available_offset),
    )
    _add_task(engine, shop_id, task_type="later", available_at=t0)

    assert _claim(engine, now=t0) is None


def test_ac_004_claim_sets_lease_fields(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    task_id = _enqueue(engine, shop_id)
    t0 = _now()

    claimed = _claim(engine, now=t0)
    assert claimed is not None
    settings = get_settings()
    assert claimed.id == task_id
    assert claimed.shop_id == shop_id
    assert claimed.lease_token
    assert len(claimed.lease_token) == 32
    assert claimed.lease_expires_at == t0 + timedelta(seconds=settings.lease_seconds)
    assert claimed.run_epoch == 1
    assert claimed.attempts == 1

    task = _task(engine, task_id)
    assert task.status == TaskStatus.RUNNING
    assert task.lease_token == claimed.lease_token
    assert task.lease_expires_at == claimed.lease_expires_at
    assert task.run_epoch == 1
    assert task.attempts == 1


@pytest.mark.concurrency
def test_ac_005_concurrent_same_shop_one_winner(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    first_id = _enqueue(engine, shop_id, task_type="first")
    _enqueue(engine, shop_id, task_type="second")
    barrier = threading.Barrier(2)

    def worker(_: int) -> ClaimedTask | None:
        with Session(engine) as session:
            barrier.wait(timeout=5)
            claimed = claim_one(session)
            session.commit()
            return claimed

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, range(2)))

    claimed = [result for result in results if result is not None]
    assert len(claimed) == 1
    assert claimed[0].id == first_id
    with Session(engine) as session:
        rows = session.scalars(select(ShopTaskQueue).order_by(ShopTaskQueue.id)).all()
        assert [row.status for row in rows] == [TaskStatus.RUNNING, TaskStatus.PENDING]


@pytest.mark.concurrency
def test_ac_006_concurrent_cross_shop_both_claim(engine: Engine, schema: None) -> None:
    shop_a = _make_shop(engine)
    shop_b = _make_shop(engine)
    task_a = _enqueue(engine, shop_a, task_type="a")
    task_b = _enqueue(engine, shop_b, task_type="b")
    barrier = threading.Barrier(2)

    def worker(_: int) -> ClaimedTask | None:
        with Session(engine) as session:
            barrier.wait(timeout=5)
            claimed = claim_one(session)
            session.commit()
            return claimed

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, range(2)))

    claimed = [result for result in results if result is not None]
    assert len(claimed) == 2
    assert {item.id for item in claimed} == {task_a, task_b}


def test_ac_007_renew_extends_and_rejects_expired(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    task_id = _enqueue(engine, shop_id)
    t0 = _now()
    claimed = _claim(engine, now=t0)
    assert claimed is not None
    settings = get_settings()

    renewed = _renew(engine, claimed, now=t0 + timedelta(seconds=5))
    assert renewed == t0 + timedelta(seconds=5 + settings.lease_seconds)

    with pytest.raises(LeaseLostError):
        _renew(engine, claimed, now=t0 + timedelta(seconds=30))
    with pytest.raises(LeaseLostError):
        _renew(engine, claimed, lease_token="wrong-token", now=t0 + timedelta(seconds=5))
    assert _task(engine, task_id).status == TaskStatus.RUNNING


def test_ac_008_complete_success_and_rejects_duplicate(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    task_id = _enqueue(engine, shop_id)
    t0 = _now()
    claimed = _claim(engine, now=t0)
    assert claimed is not None

    _complete(engine, claimed, now=t0 + timedelta(seconds=1))
    task = _task(engine, task_id)
    assert task.status == TaskStatus.SUCCESS
    assert task.lease_token is None
    assert task.lease_expires_at is None
    assert task.last_error is None
    assert task.run_epoch == 1

    with pytest.raises(LeaseLostError):
        _complete(engine, claimed, now=t0 + timedelta(seconds=2))
    assert _task(engine, task_id).status == TaskStatus.SUCCESS


def test_ac_009_fail_retryable_and_permanent(engine: Engine, schema: None) -> None:
    shop_retry = _make_shop(engine)
    shop_permanent = _make_shop(engine)
    retry_id = _enqueue(engine, shop_retry, task_type="retry")
    permanent_id = _enqueue(engine, shop_permanent, task_type="permanent")
    t0 = _now()
    settings = get_settings()

    claimed = [_claim(engine, now=t0), _claim(engine, now=t0)]
    by_id = {item.id: item for item in claimed if item is not None}
    assert set(by_id) == {retry_id, permanent_id}

    status = _fail(
        engine,
        by_id[retry_id],
        error="boom",
        retryable=True,
        now=t0 + timedelta(seconds=1),
    )
    assert status == TaskStatus.RETRY_WAIT
    retry_task = _task(engine, retry_id)
    assert retry_task.status == TaskStatus.RETRY_WAIT
    assert retry_task.available_at == t0 + timedelta(seconds=1 + settings.retry_base_seconds)
    assert retry_task.lease_token is None
    assert retry_task.lease_expires_at is None
    assert retry_task.attempts == 1
    assert retry_task.last_error == "boom"

    status = _fail(
        engine,
        by_id[permanent_id],
        error="bad input",
        retryable=False,
        now=t0 + timedelta(seconds=1),
    )
    assert status == TaskStatus.FAILED
    assert _task(engine, permanent_id).status == TaskStatus.FAILED


def test_ac_009_fail_exhausts_attempts(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    task_id = _enqueue(engine, shop_id, max_attempts=2)
    t0 = _now()
    settings = get_settings()

    first = _claim(engine, now=t0)
    assert first is not None
    assert _fail(engine, first, error="first", now=t0 + timedelta(seconds=1)) == (
        TaskStatus.RETRY_WAIT
    )
    assert _claim(engine, now=t0 + timedelta(seconds=2)) is None

    second = _claim(
        engine,
        now=t0 + timedelta(seconds=1 + settings.retry_base_seconds + 1),
    )
    assert second is not None
    assert second.attempts == 2
    assert _fail(engine, second, error="second", now=t0 + timedelta(seconds=40)) == (
        TaskStatus.FAILED
    )
    task = _task(engine, task_id)
    assert task.status == TaskStatus.FAILED
    assert task.attempts == 2
    assert task.lease_token is None


def test_ac_010_mark_uncertain_not_claimable(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    first_id = _enqueue(engine, shop_id, task_type="first")
    _enqueue(engine, shop_id, task_type="second")
    t0 = _now()
    claimed = _claim(engine, now=t0)
    assert claimed is not None

    _mark_uncertain(engine, claimed, error="timeout", now=t0 + timedelta(seconds=1))
    task = _task(engine, first_id)
    assert task.status == TaskStatus.UNCERTAIN
    assert task.lease_token is None
    assert task.lease_expires_at is None
    assert task.last_error == "timeout"
    assert _claim(engine, now=t0 + timedelta(seconds=100)) is None


def test_ac_011_reap_respects_grace_and_rejects_stale(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    task_id = _enqueue(engine, shop_id)
    t0 = _now()
    claimed = _claim(engine, now=t0)
    assert claimed is not None
    settings = get_settings()

    grace_now = t0 + timedelta(seconds=settings.lease_seconds + 1)
    assert _reap(engine, now=grace_now) == 0
    assert _task(engine, task_id).status == TaskStatus.RUNNING

    reap_now = t0 + timedelta(seconds=settings.lease_seconds + 1 + settings.lease_grace_seconds)
    assert _reap(engine, now=reap_now) == 1
    task = _task(engine, task_id)
    assert task.status == TaskStatus.RETRY_WAIT
    assert task.lease_token is None
    assert task.lease_expires_at is None
    assert task.last_error is not None
    assert "lease expired" in task.last_error
    assert task.available_at == reap_now + timedelta(seconds=settings.retry_base_seconds)

    with pytest.raises(LeaseLostError):
        _complete(engine, claimed, now=reap_now + timedelta(seconds=1))
    assert _reap(engine, now=reap_now + timedelta(seconds=1)) == 0


def test_ac_011_reap_max_attempts_and_ignores_non_running(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    t0 = _now()
    running_id = _add_task(
        engine,
        shop_id,
        status=TaskStatus.RUNNING,
        attempts=3,
        max_attempts=3,
        lease_token="expired",
        lease_expires_at=t0 - timedelta(seconds=10),
        run_epoch=1,
    )
    blocked_id = _add_task(engine, shop_id, status=TaskStatus.BLOCKED, available_at=t0)
    pending_id = _add_task(engine, shop_id, status=TaskStatus.PENDING, available_at=t0)
    success_id = _add_task(engine, shop_id, status=TaskStatus.SUCCESS, available_at=t0)

    assert _reap(engine, now=t0) == 1
    task = _task(engine, running_id)
    assert task.status == TaskStatus.FAILED
    assert task.lease_token is None
    assert task.lease_expires_at is None
    assert task.last_error is not None
    assert "lease expired" in task.last_error
    assert _task(engine, blocked_id).status == TaskStatus.BLOCKED
    assert _task(engine, pending_id).status == TaskStatus.PENDING
    assert _task(engine, success_id).status == TaskStatus.SUCCESS


def test_ac_012_lease_state_check(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    cases = [
        {"status": TaskStatus.RUNNING},
        {
            "status": TaskStatus.RUNNING,
            "lease_token": "x",
            "lease_expires_at": utcnow(),
            "run_epoch": 0,
        },
        {
            "status": TaskStatus.SUCCESS,
            "lease_token": "x",
            "lease_expires_at": utcnow(),
        },
    ]
    for values in cases:
        with Session(engine) as session, pytest.raises(DBAPIError) as excinfo:
            session.add(ShopTaskQueue(shop_id=shop_id, task_type="bad", **values))
            session.flush()
        assert "ck_task_lease_state" in str(excinfo.value)


def test_ac_012_attempt_range_checks(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    cases = [
        ({"attempts": 4, "max_attempts": 3}, "ck_task_attempt_range"),
        ({"attempts": -1, "max_attempts": 3}, "ck_task_attempt_range"),
        ({"attempts": 0, "max_attempts": 0}, "ck_task_max_attempts"),
        ({"run_epoch": -1}, "ck_task_run_epoch"),
    ]
    for values, name in cases:
        with Session(engine) as session, pytest.raises(DBAPIError) as excinfo:
            session.add(ShopTaskQueue(shop_id=shop_id, task_type="bad", **values))
            session.flush()
        assert name in str(excinfo.value)


def test_ac_013_delayed_task_not_claimable_until_due(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    t0 = _now()
    task_id = _add_task(engine, shop_id, available_at=t0 + timedelta(seconds=60))

    assert _claim(engine, now=t0) is None
    claimed = _claim(engine, now=t0 + timedelta(seconds=61))
    assert claimed is not None
    assert claimed.id == task_id


def test_ac_014_stale_token_rejected_for_all_transitions(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    task_id = _enqueue(engine, shop_id)
    t0 = _now()
    old = _claim(engine, now=t0)
    assert old is not None
    settings = get_settings()

    reap_now = t0 + timedelta(seconds=settings.lease_seconds + settings.lease_grace_seconds + 1)
    assert _reap(engine, now=reap_now) == 1
    new = _claim(
        engine,
        now=reap_now + timedelta(seconds=settings.retry_base_seconds + 1),
    )
    assert new is not None
    assert new.id == task_id
    assert new.run_epoch == old.run_epoch + 1
    assert new.lease_token != old.lease_token

    with pytest.raises(LeaseLostError):
        _renew(engine, old, now=reap_now + timedelta(seconds=2))
    with pytest.raises(LeaseLostError):
        _complete(engine, old, now=reap_now + timedelta(seconds=2))
    with pytest.raises(LeaseLostError):
        _fail(engine, old, error="old", now=reap_now + timedelta(seconds=2))
    with pytest.raises(LeaseLostError):
        _mark_uncertain(engine, old, error="old", now=reap_now + timedelta(seconds=2))

    _complete(engine, new, now=reap_now + timedelta(seconds=3))
    assert _task(engine, task_id).status == TaskStatus.SUCCESS


def test_ac_015_exhausted_task_not_claimable(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    t0 = _now()
    _add_task(engine, shop_id, attempts=3, max_attempts=3, available_at=t0)

    assert _claim(engine, now=t0) is None
