"""M3-02 Webhook 事件收据、幂等与入队测试。"""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from uuid import uuid4

import pytest
from app.enums import TaskStatus
from app.models import Base, Shop, ShopTaskQueue, WebhookEvent
from app.repositories.errors import ShopNotFoundError
from app.repositories.tasks import enqueue
from app.repositories.webhooks import (
    WebhookIngestResult,
    build_event_key,
    ingest_webhook,
)
from app.utils import utcnow
from sqlalchemy import func, select, text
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
        for table in ("sync_job_chunks", "sync_jobs", "webhook_events", "shop_task_queue", "shops"):
            conn.execute(text(f"DELETE FROM {table}"))
    yield


def _make_shop(engine: Engine, platform: str = "shopline") -> int:
    with Session(engine) as session:
        shop = Shop(platform=platform, domain=f"wh-{uuid4().hex[:10]}.com")
        session.add(shop)
        session.commit()
        return shop.id


def _ingest(
    engine: Engine,
    *,
    shop_id: int,
    platform: str = "shopline",
    event_key: str = "evt-1",
    event_key_source: str = "header",
    topic: str = "products/update",
    payload: dict[str, object] | None = None,
    now: datetime | None = None,
) -> WebhookIngestResult:
    with Session(engine) as session:
        result = ingest_webhook(
            session,
            shop_id=shop_id,
            platform=platform,
            event_key=event_key,
            event_key_source=event_key_source,
            topic=topic,
            payload=payload or {"id": 1, "resource": "product"},
            now=now,
        )
        session.commit()
        return result


def _event(engine: Engine, event_id: int) -> WebhookEvent:
    with Session(engine) as session:
        event = session.get(WebhookEvent, event_id)
        assert event is not None
        return event


def _task(engine: Engine, task_id: int) -> ShopTaskQueue:
    with Session(engine) as session:
        task = session.get(ShopTaskQueue, task_id)
        assert task is not None
        return task


def _counts(engine: Engine) -> tuple[int, int]:
    with Session(engine) as session:
        event_count = session.scalar(select(func.count()).select_from(WebhookEvent))
        task_count = session.scalar(select(func.count()).select_from(ShopTaskQueue))
        return int(event_count or 0), int(task_count or 0)


def test_ac_001_ingest_new_event(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    t0 = utcnow().replace(microsecond=0)
    payload = {"id": 123, "resource": "product", "action": "update"}
    result = _ingest(engine, shop_id=shop_id, payload=payload, now=t0)

    assert result.duplicate is False
    assert result.task_id is not None
    event = _event(engine, result.event_id)
    assert event.shop_id == shop_id
    assert event.platform == "shopline"
    assert event.event_key == "evt-1"
    assert event.event_key_source == "header"
    assert event.topic == "products/update"
    assert event.payload == payload
    assert event.task_id == result.task_id
    assert event.received_at == t0
    assert _counts(engine) == (1, 1)


def test_ac_002_duplicate_returns_existing(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    first = _ingest(engine, shop_id=shop_id, payload={"id": 1})
    second = _ingest(engine, shop_id=shop_id, payload={"id": 2})

    assert first.duplicate is False
    assert second.duplicate is True
    assert second.event_id == first.event_id
    assert second.task_id == first.task_id
    assert _counts(engine) == (1, 1)


@pytest.mark.concurrency
def test_ac_003_concurrent_duplicate(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    barrier = threading.Barrier(2)

    def worker(_: int) -> WebhookIngestResult:
        with Session(engine) as session:
            barrier.wait(timeout=5)
            result = ingest_webhook(
                session,
                shop_id=shop_id,
                platform="shopline",
                event_key="evt-concurrent",
                event_key_source="header",
                topic="products/update",
                payload={"id": 9},
            )
            session.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, range(2)))

    assert sorted(result.duplicate for result in results) == [False, True]
    assert len({result.event_id for result in results}) == 1
    assert len({result.task_id for result in results}) == 1
    assert _counts(engine) == (1, 1)


def test_ac_004_same_key_different_scope(engine: Engine, schema: None) -> None:
    shopify_id = _make_shop(engine, platform="shopify")
    shopline_id = _make_shop(engine, platform="shopline")

    first = _ingest(engine, shop_id=shopify_id, platform="shopify", event_key="same-key")
    second = _ingest(engine, shop_id=shopline_id, platform="shopline", event_key="same-key")

    assert first.duplicate is False
    assert second.duplicate is False
    assert first.event_id != second.event_id
    assert first.task_id != second.task_id
    assert _counts(engine) == (2, 2)


def test_ac_005_invalid_shop_or_platform(engine: Engine, schema: None) -> None:
    with pytest.raises(ShopNotFoundError):
        _ingest(engine, shop_id=999999)

    shop_id = _make_shop(engine, platform="shopline")
    with pytest.raises(ValueError):
        _ingest(engine, shop_id=shop_id, platform="shopify")

    assert _counts(engine) == (0, 0)


def test_ac_006_event_key_helper(engine: Engine, schema: None) -> None:
    body = b'{"id": 1}'
    assert build_event_key("  evt-123  ", body) == ("evt-123", "header")
    assert build_event_key(None, body) == (
        hashlib.sha256(body).hexdigest(),
        "body_hash",
    )
    assert build_event_key("x" * 129, body) == (
        hashlib.sha256(body).hexdigest(),
        "body_hash",
    )
    assert build_event_key("x" * 128, body) == ("x" * 128, "header")


def test_ac_007_task_delete_keeps_event(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    first = _ingest(engine, shop_id=shop_id)
    assert first.task_id is not None

    with Session(engine) as session:
        task = session.get(ShopTaskQueue, first.task_id)
        assert task is not None
        session.delete(task)
        session.commit()

    event = _event(engine, first.event_id)
    assert event.task_id is None
    duplicate = _ingest(engine, shop_id=shop_id)
    assert duplicate.duplicate is True
    assert duplicate.event_id == first.event_id
    assert duplicate.task_id is None
    assert _counts(engine) == (1, 0)


def test_ac_008_validation(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    cases = [
        {"event_key": ""},
        {"event_key": "x" * 129},
        {"event_key_source": "bad"},
        {"topic": ""},
        {"topic": "x" * 65},
        {"payload": []},
    ]
    for index, overrides in enumerate(cases):
        payload = overrides.pop("payload", {"id": index})
        with Session(engine) as session, pytest.raises(ValueError):
            ingest_webhook(
                session,
                shop_id=shop_id,
                platform="shopline",
                event_key=overrides.get("event_key", f"evt-{index}"),
                event_key_source=overrides.get("event_key_source", "header"),
                topic=overrides.get("topic", "products/update"),
                payload=payload,
            )
    assert _counts(engine) == (0, 0)


def test_ac_009_db_constraints(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    with Session(engine) as session, pytest.raises(DBAPIError) as excinfo:
        session.add(
            WebhookEvent(
                shop_id=shop_id,
                platform="amazon",
                event_key="evt-platform",
                event_key_source="header",
                topic="products/update",
            )
        )
        session.flush()
    assert "ck_webhook_events_platform" in str(excinfo.value)

    with Session(engine) as session, pytest.raises(DBAPIError) as excinfo:
        session.add(
            WebhookEvent(
                shop_id=shop_id,
                platform="shopline",
                event_key="evt-source",
                event_key_source="bad",
                topic="products/update",
            )
        )
        session.flush()
    assert "ck_webhook_events_source" in str(excinfo.value)

    with Session(engine) as session:
        session.add(
            WebhookEvent(
                shop_id=shop_id,
                platform="shopline",
                event_key="evt-dup",
                event_key_source="header",
                topic="products/update",
            )
        )
        session.flush()
        with pytest.raises(DBAPIError) as excinfo:
            session.add(
                WebhookEvent(
                    shop_id=shop_id,
                    platform="shopline",
                    event_key="evt-dup",
                    event_key_source="header",
                    topic="products/update",
                )
            )
            session.flush()
        assert "uq_webhook_events_key" in str(excinfo.value)
        session.rollback()

    with Session(engine) as session:
        task = enqueue(session, shop_id, "webhook")
        session.flush()
        task_id = task.id
        session.add(
            WebhookEvent(
                shop_id=shop_id,
                platform="shopline",
                event_key="evt-task-1",
                event_key_source="header",
                topic="products/update",
                task_id=task_id,
            )
        )
        session.flush()
        with pytest.raises(DBAPIError) as excinfo:
            session.add(
                WebhookEvent(
                    shop_id=shop_id,
                    platform="shopline",
                    event_key="evt-task-2",
                    event_key_source="header",
                    topic="products/update",
                    task_id=task_id,
                )
            )
            session.flush()
        assert "uq_webhook_events_task" in str(excinfo.value)
        session.rollback()


def test_ac_010_task_contract(engine: Engine, schema: None) -> None:
    shop_id = _make_shop(engine)
    payload = {"id": 7, "resource": "product"}
    result = _ingest(engine, shop_id=shop_id, payload=payload)
    assert result.task_id is not None
    task = _task(engine, result.task_id)
    assert task.shop_id == shop_id
    assert task.task_type == "webhook"
    assert task.status == TaskStatus.PENDING
    assert task.payload == {
        "event_id": result.event_id,
        "topic": "products/update",
        "platform": "shopline",
    }
    event = _event(engine, result.event_id)
    assert event.payload == payload
    assert event.task_id == task.id


def test_ac_011_task_failure_rolls_back_event(
    engine: Engine, schema: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.repositories.webhooks as webhooks

    shop_id = _make_shop(engine)

    def boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("enqueue failed")

    monkeypatch.setattr(webhooks, "enqueue", boom)
    with Session(engine) as session:
        with pytest.raises(RuntimeError):
            ingest_webhook(
                session,
                shop_id=shop_id,
                platform="shopline",
                event_key="evt-rollback",
                event_key_source="header",
                topic="products/update",
                payload={"id": 1},
            )
        session.rollback()

    assert _counts(engine) == (0, 0)
