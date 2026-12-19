"""Webhook 平台适配器与签名校验。"""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol


class WebhookSignatureError(Exception):
    """签名缺失或校验失败。"""


class WebhookRequestError(Exception):
    """Webhook header 不完整或格式不合法。"""


@dataclass(frozen=True, slots=True)
class WebhookEnvelope:
    shop_domain: str
    topic: str
    platform_event_id: str | None


class WebhookAdapter(Protocol):
    def verify_and_parse(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        secret: str,
    ) -> WebhookEnvelope: ...


class ShopifyAdapter:
    """Shopify Webhook：base64 HMAC-SHA256 + X-Shopify-* header。"""

    def verify_and_parse(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        secret: str,
    ) -> WebhookEnvelope:
        received = headers.get("X-Shopify-Hmac-Sha256")
        if not received:
            raise WebhookSignatureError("missing signature")
        expected = base64.b64encode(
            hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).digest()
        ).decode("ascii")
        if not hmac.compare_digest(expected, received.strip()):
            raise WebhookSignatureError("invalid signature")

        shop_domain = (headers.get("X-Shopify-Shop-Domain") or "").strip()
        topic = (headers.get("X-Shopify-Topic") or "").strip()
        if not shop_domain or not topic:
            raise WebhookRequestError("missing shop domain or topic")

        event_id = (headers.get("X-Shopify-Webhook-Id") or "").strip() or None
        return WebhookEnvelope(
            shop_domain=shop_domain,
            topic=topic,
            platform_event_id=event_id,
        )


_ADAPTERS: dict[str, WebhookAdapter] = {"shopify": ShopifyAdapter()}


def get_adapter(platform: str) -> WebhookAdapter | None:
    return _ADAPTERS.get(platform)
