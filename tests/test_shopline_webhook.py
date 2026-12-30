"""SHOPLINE 私有应用（godgoods.myshopline.com）入站 Webhook 测试。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from app.api.main import create_app
from app.config import get_settings
from app.models import Base, Shop, ShopTaskQueue, WebhookEvent
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

pytestmark = pytest.mark.integration

SHOPLINE_DOMAIN = "godgoods.myshopline.com"
SHOPLINE_SECRET = "test-shopline-app-secret"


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


@pytest.fixture(autouse=True)
def shopline_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "shopline_app_secret", SHOPLINE_SECRET)
    monkeypatch.setattr("app.api.routes.notify_work_available", lambda: True)


@pytest.fixture
def client(engine: Engine, schema: None) -> Iterator[TestClient]:
    with TestClient(create_app(engine)) as test_client:
        yield test_client


@dataclass(frozen=True)
class _Shop:
    id: int
    domain: str


def _make_shop(engine: Engine) -> _Shop:
    with Session(engine) as session:
        shop = Shop(platform="shopline", domain=SHOPLINE_DOMAIN)
        session.add(shop)
        session.commit()
        shop_id = shop.id
    return _Shop(id=shop_id, domain=SHOPLINE_DOMAIN)


def _body(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _headers(
    body: bytes,
    *,
    shop_domain: str = SHOPLINE_DOMAIN,
    topic: str = "products/update",
    event_id: str | None = "evt-shopline-1",
    signature: str | None = None,
    hex_signature: bool = False,
) -> dict[str, str]:
    digest = hmac.new(
        SHOPLINE_SECRET.encode("utf-8"),
        body,
        hashlib.sha256,
    ).digest()
    if signature is None:
        signature = digest.hex() if hex_signature else base64.b64encode(digest).decode("ascii")
    headers = {
        "Content-Type": "application/json",
        "X-Shopline-Topic": topic,
        "X-Shopline-Shop-Domain": shop_domain,
        "X-Shopline-Hmac-Sha256": signature,
    }
    if event_id is not None:
        headers["X-Shopline-Webhook-Id"] = event_id
    return headers


def _counts(engine: Engine) -> tuple[int, int]:
    with Session(engine) as session:
        events = session.scalar(select(func.count()).select_from(WebhookEvent))
        tasks = session.scalar(select(func.count()).select_from(ShopTaskQueue))
    return int(events or 0), int(tasks or 0)


def _event(engine: Engine, event_id: int) -> WebhookEvent:
    with Session(engine) as session:
        event = session.get(WebhookEvent, event_id)
        assert event is not None
        return event


def test_ac_001_shopline_webhook_new_event(
    client: TestClient, engine: Engine, schema: None
) -> None:
    shop = _make_shop(engine)
    body = _body({"id": 1, "title": "Godgoods product"})
    response = client.post(
        "/webhooks/shopline",
        content=body,
        headers=_headers(body),
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["duplicate"] is False
    assert payload["task_id"] is not None
    assert _counts(engine) == (1, 1)
    event = _event(engine, payload["event_id"])
    assert event.shop_id == shop.id
    assert event.platform == "shopline"
    assert event.event_key == "evt-shopline-1"
    assert event.topic == "products/update"
    assert event.payload == {"id": 1, "title": "Godgoods product"}


def test_ac_002_shopline_duplicate(client: TestClient, engine: Engine, schema: None) -> None:
    _make_shop(engine)
    body = _body({"id": 1})
    headers = _headers(body, event_id="evt-shopline-2")

    first = client.post("/webhooks/shopline", content=body, headers=headers)
    second = client.post("/webhooks/shopline", content=body, headers=headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["duplicate"] is False
    assert second.json()["duplicate"] is True
    assert second.json()["event_id"] == first.json()["event_id"]
    assert _counts(engine) == (1, 1)


def test_ac_003_shopline_hex_signature_accepted(
    client: TestClient, engine: Engine, schema: None
) -> None:
    _make_shop(engine)
    body = _body({"id": 2})
    response = client.post(
        "/webhooks/shopline",
        content=body,
        headers=_headers(body, event_id="evt-shopline-3", hex_signature=True),
    )

    assert response.status_code == 200
    assert response.json()["duplicate"] is False


def test_ac_004_shopline_invalid_signature(
    client: TestClient, engine: Engine, schema: None
) -> None:
    _make_shop(engine)
    body = _body({"id": 1})
    headers = _headers(body, event_id="evt-shopline-4", signature="bad-signature")

    response = client.post("/webhooks/shopline", content=body, headers=headers)

    assert response.status_code == 401
    assert _counts(engine) == (0, 0)


def test_ac_005_shopline_unknown_shop(client: TestClient, engine: Engine, schema: None) -> None:
    _make_shop(engine)
    body = _body({"id": 1})
    headers = _headers(
        body,
        shop_domain="unknown.myshopline.com",
        event_id="evt-shopline-5",
    )

    response = client.post("/webhooks/shopline", content=body, headers=headers)

    assert response.status_code == 404
    assert _counts(engine) == (0, 0)


def test_ac_006_shopline_missing_topic(client: TestClient, engine: Engine, schema: None) -> None:
    _make_shop(engine)
    body = _body({"id": 1})
    headers = _headers(body, event_id="evt-shopline-6")
    del headers["X-Shopline-Topic"]

    response = client.post("/webhooks/shopline", content=body, headers=headers)

    assert response.status_code == 400
    assert _counts(engine) == (0, 0)


def test_ac_007_shopline_missing_signature(
    client: TestClient, engine: Engine, schema: None
) -> None:
    _make_shop(engine)
    body = _body({"id": 1})
    headers = _headers(body, event_id="evt-shopline-7")
    del headers["X-Shopline-Hmac-Sha256"]

    response = client.post("/webhooks/shopline", content=body, headers=headers)

    assert response.status_code == 401
    assert _counts(engine) == (0, 0)
