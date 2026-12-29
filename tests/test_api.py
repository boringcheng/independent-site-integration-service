"""M3-03 FastAPI 端点、Webhook 验签与管理 API 测试。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Iterator
from dataclasses import dataclass
from uuid import uuid4

import pytest
from app.api.main import create_app
from app.config import get_settings
from app.models import Base, Shop, ShopTaskQueue, WebhookEvent
from app.repositories.jobs import create_job
from app.repositories.tasks import enqueue
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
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
def client(engine: Engine, schema: None) -> Iterator[TestClient]:
    app = create_app(engine)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def wakeup_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """API 测试不连接 Redis；记录应在 commit 后发生的唤醒调用。"""
    calls: list[int] = []

    def record() -> bool:
        calls.append(1)
        return True

    monkeypatch.setattr("app.api.routes.notify_work_available", record)
    return calls


@dataclass(frozen=True)
class _Shop:
    id: int
    domain: str
    platform: str


def _make_shop(engine: Engine, *, platform: str = "shopify") -> _Shop:
    domain = f"api-{uuid4().hex[:10]}.com"
    with Session(engine) as session:
        shop = Shop(platform=platform, domain=domain)
        session.add(shop)
        session.commit()
        shop_id = shop.id
    return _Shop(id=shop_id, domain=domain, platform=platform)


def _body(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _shopify_headers(
    body: bytes,
    *,
    shop_domain: str,
    topic: str = "products/update",
    event_id: str | None = "evt-1",
    signature: str | None = None,
) -> dict[str, str]:
    secret = get_settings().webhook_secret
    if signature is None:
        signature = base64.b64encode(
            hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
        ).decode("ascii")
    headers = {
        "Content-Type": "application/json",
        "X-Shopify-Shop-Domain": shop_domain,
        "X-Shopify-Topic": topic,
        "X-Shopify-Hmac-Sha256": signature,
    }
    if event_id is not None:
        headers["X-Shopify-Webhook-Id"] = event_id
    return headers


def _api_key_headers() -> dict[str, str]:
    return {"X-API-Key": get_settings().api_key}


def _counts(engine: Engine) -> tuple[int, int]:
    with Session(engine) as session:
        event_count = session.scalar(select(func.count()).select_from(WebhookEvent))
        task_count = session.scalar(select(func.count()).select_from(ShopTaskQueue))
        return int(event_count or 0), int(task_count or 0)


def _task(engine: Engine, task_id: int) -> ShopTaskQueue:
    with Session(engine) as session:
        task = session.get(ShopTaskQueue, task_id)
        assert task is not None
        return task


def _event(engine: Engine, event_id: int) -> WebhookEvent:
    with Session(engine) as session:
        event = session.get(WebhookEvent, event_id)
        assert event is not None
        return event


def test_ac_001_healthz(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ac_002_webhook_new_event(client: TestClient, engine: Engine, schema: None) -> None:
    shop = _make_shop(engine)
    body = _body({"id": 123, "resource": "product"})
    response = client.post(
        "/webhooks/shopify",
        content=body,
        headers=_shopify_headers(body, shop_domain=shop.domain, event_id="evt-002"),
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["duplicate"] is False
    assert payload["task_id"] is not None
    assert _counts(engine) == (1, 1)
    event = _event(engine, payload["event_id"])
    task = _task(engine, payload["task_id"])
    assert event.event_key == "evt-002"
    assert event.payload == {"id": 123, "resource": "product"}
    assert event.task_id == task.id
    assert task.task_type == "webhook"
    assert task.payload == {
        "event_id": event.id,
        "topic": "products/update",
        "platform": "shopify",
    }


def test_ac_003_webhook_duplicate(client: TestClient, engine: Engine, schema: None) -> None:
    shop = _make_shop(engine)
    body = _body({"id": 1})
    headers = _shopify_headers(body, shop_domain=shop.domain, event_id="evt-003")

    first = client.post("/webhooks/shopify", content=body, headers=headers)
    second = client.post("/webhooks/shopify", content=body, headers=headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["duplicate"] is False
    assert second.json()["duplicate"] is True
    assert second.json()["event_id"] == first.json()["event_id"]
    assert second.json()["task_id"] == first.json()["task_id"]
    assert _counts(engine) == (1, 1)


def test_ac_004_webhook_signature_rejected(
    client: TestClient, engine: Engine, schema: None
) -> None:
    shop = _make_shop(engine)
    body = _body({"id": 1})
    bad_headers = _shopify_headers(body, shop_domain=shop.domain, signature="bad")
    missing_headers = _shopify_headers(body, shop_domain=shop.domain)
    del missing_headers["X-Shopify-Hmac-Sha256"]

    assert client.post("/webhooks/shopify", content=body, headers=bad_headers).status_code == 401
    assert (
        client.post("/webhooks/shopify", content=body, headers=missing_headers).status_code == 401
    )
    assert _counts(engine) == (0, 0)


def test_ac_005_webhook_unknown_shop(client: TestClient, engine: Engine, schema: None) -> None:
    body = _body({"id": 1})
    headers = _shopify_headers(body, shop_domain="unknown.example.com", event_id="evt-005")

    response = client.post("/webhooks/shopify", content=body, headers=headers)

    assert response.status_code == 404
    assert _counts(engine) == (0, 0)


def test_ac_006_webhook_platform_mismatch(client: TestClient, engine: Engine, schema: None) -> None:
    shop = _make_shop(engine, platform="shopline")
    body = _body({"id": 1})
    headers = _shopify_headers(body, shop_domain=shop.domain, event_id="evt-006")

    response = client.post("/webhooks/shopify", content=body, headers=headers)

    assert response.status_code == 400
    assert _counts(engine) == (0, 0)


def test_ac_007_webhook_invalid_payload(client: TestClient, engine: Engine, schema: None) -> None:
    shop = _make_shop(engine)
    valid_body = _body({"id": 1})

    bad_json = b"{not-json"
    bad_json_headers = _shopify_headers(bad_json, shop_domain=shop.domain, event_id="evt-007a")
    assert (
        client.post("/webhooks/shopify", content=bad_json, headers=bad_json_headers).status_code
        == 400
    )

    array_body = b"[]"
    array_headers = _shopify_headers(array_body, shop_domain=shop.domain, event_id="evt-007b")
    assert (
        client.post("/webhooks/shopify", content=array_body, headers=array_headers).status_code
        == 400
    )

    missing_topic = _shopify_headers(valid_body, shop_domain=shop.domain, event_id="evt-007c")
    del missing_topic["X-Shopify-Topic"]
    assert (
        client.post("/webhooks/shopify", content=valid_body, headers=missing_topic).status_code
        == 400
    )
    assert _counts(engine) == (0, 0)


def test_ac_008_management_api_key(client: TestClient, engine: Engine, schema: None) -> None:
    shop = _make_shop(engine)
    with Session(engine) as session:
        task = enqueue(session, shop.id, "sync_inventory")
        task_id = task.id
        session.commit()

    path = f"/tasks/{task_id}"
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get(path, headers=_api_key_headers()).status_code == 200


def test_ac_009_create_and_get_task(client: TestClient, engine: Engine, schema: None) -> None:
    shop = _make_shop(engine)
    response = client.post(
        f"/shops/{shop.id}/tasks",
        headers=_api_key_headers(),
        json={
            "task_type": "sync_inventory",
            "payload": {"limit": 10},
            "max_attempts": 2,
            "delay_seconds": 0,
        },
    )
    assert response.status_code == 201
    created = response.json()
    assert created["status"] == "PENDING"
    assert created["attempts"] == 0
    assert created["max_attempts"] == 2
    assert created["payload"] == {"limit": 10}

    fetched = client.get(f"/tasks/{created['id']}", headers=_api_key_headers())
    assert fetched.status_code == 200
    assert fetched.json()["id"] == created["id"]
    assert fetched.json()["status"] == "PENDING"


def test_ac_010_get_job_and_event(client: TestClient, engine: Engine, schema: None) -> None:
    shop = _make_shop(engine)
    with Session(engine) as session:
        job = create_job(
            session,
            shop.id,
            job_type="inventory_sync",
            total_items=4500,
            chunk_size=2000,
        )
        job_id = job.id
        session.commit()

    body = _body({"id": 1})
    webhook = client.post(
        "/webhooks/shopify",
        content=body,
        headers=_shopify_headers(body, shop_domain=shop.domain, event_id="evt-010"),
    )
    assert webhook.status_code == 200
    event_id = webhook.json()["event_id"]
    task_id = webhook.json()["task_id"]

    job_response = client.get(f"/jobs/{job_id}", headers=_api_key_headers())
    assert job_response.status_code == 200
    assert job_response.json()["total_chunks"] == 3
    assert job_response.json()["finished_chunks"] == 0
    assert job_response.json()["status"] == "RUNNING"

    event_response = client.get(
        f"/webhook-events/{event_id}",
        headers=_api_key_headers(),
    )
    assert event_response.status_code == 200
    assert event_response.json()["event_key"] == "evt-010"
    assert event_response.json()["topic"] == "products/update"
    assert event_response.json()["task_id"] == task_id


def test_ac_011_management_not_found(client: TestClient, engine: Engine, schema: None) -> None:
    headers = _api_key_headers()
    assert client.get("/tasks/999999", headers=headers).status_code == 404
    assert client.get("/jobs/999999", headers=headers).status_code == 404
    assert client.get("/webhook-events/999999", headers=headers).status_code == 404
    assert (
        client.post(
            "/shops/999999/tasks",
            headers=headers,
            json={"task_type": "sync_inventory"},
        ).status_code
        == 404
    )


def test_ac_012_response_redaction(client: TestClient, engine: Engine, schema: None) -> None:
    shop = _make_shop(engine)
    body = _body({"id": 1})
    webhook = client.post(
        "/webhooks/shopify",
        content=body,
        headers=_shopify_headers(body, shop_domain=shop.domain, event_id="evt-012"),
    )
    assert webhook.status_code == 200
    assert set(webhook.json()) == {"event_id", "task_id", "duplicate"}
    assert "secret" not in webhook.text
    assert "api_key" not in webhook.text
    assert "lease_token" not in webhook.text

    task_response = client.get(
        f"/tasks/{webhook.json()['task_id']}",
        headers=_api_key_headers(),
    )
    assert task_response.status_code == 200
    assert "lease_token" not in task_response.json()
    assert "lease_expires_at" not in task_response.json()
    assert "api_key" not in task_response.json()


def test_ac_013_unsupported_platform(client: TestClient, engine: Engine, schema: None) -> None:
    body = _body({"id": 1})
    response = client.post("/webhooks/shopline", content=body)

    assert response.status_code == 400
    assert _counts(engine) == (0, 0)


def test_ac_014_after_commit_wakeup(
    client: TestClient,
    engine: Engine,
    schema: None,
    wakeup_calls: list[int],
) -> None:
    shop = _make_shop(engine)
    body = _body({"id": 1})
    headers = _shopify_headers(body, shop_domain=shop.domain, event_id="evt-014")

    first = client.post("/webhooks/shopify", content=body, headers=headers)
    assert first.status_code == 200
    assert len(wakeup_calls) == 1

    duplicate = client.post("/webhooks/shopify", content=body, headers=headers)
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True
    assert len(wakeup_calls) == 1

    created = client.post(
        f"/shops/{shop.id}/tasks",
        headers=_api_key_headers(),
        json={
            "task_type": "inventory_sync",
            "payload": {"total_items": 4000, "chunk_size": 2000},
        },
    )
    assert created.status_code == 201
    assert len(wakeup_calls) == 2
