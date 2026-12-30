"""Webhook 平台适配器与签名校验。"""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from app.config import get_settings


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


class ShoplineAdapter:
    """SHOPLINE Webhook：HMAC-SHA256(raw body, app secret) + X-Shopline-* header。"""

    def verify_and_parse(
        self,
        headers: Mapping[str, str],
        raw_body: bytes,
        secret: str,
    ) -> WebhookEnvelope:
        received = headers.get("X-Shopline-Hmac-Sha256")
        if not received:
            raise WebhookSignatureError("missing signature")
        digest = hmac.new(
            secret.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).digest()
        # 官方 Webhook 示例使用 Base64；通用加签文档示例使用 hex。
        # 同时接受同一 HMAC 的两种文本编码，避免因文档差异误拒真实投递。
        candidates = (
            base64.b64encode(digest).decode("ascii"),
            digest.hex(),
        )
        provided = received.strip()
        if not any(hmac.compare_digest(provided, candidate) for candidate in candidates):
            raise WebhookSignatureError("invalid signature")

        shop_domain = (headers.get("X-Shopline-Shop-Domain") or "").strip()
        topic = (headers.get("X-Shopline-Topic") or "").strip()
        if not shop_domain or not topic:
            raise WebhookRequestError("missing shop domain or topic")

        event_id = (headers.get("X-Shopline-Webhook-Id") or "").strip() or None
        return WebhookEnvelope(
            shop_domain=shop_domain,
            topic=topic,
            platform_event_id=event_id,
        )


_ADAPTERS: dict[str, WebhookAdapter] = {
    "shopify": ShopifyAdapter(),
    "shopline": ShoplineAdapter(),
}


def get_adapter(platform: str) -> WebhookAdapter | None:
    return _ADAPTERS.get(platform)


def get_webhook_secret(platform: str) -> str:
    """按平台选择 Webhook 验签密钥；不把 SHOPLINE app secret 与用错。"""
    settings = get_settings()
    secret = settings.shopline_app_secret if platform == "shopline" else settings.webhook_secret
    if not secret:
        raise WebhookRequestError(f"{platform} webhook secret is not configured")
    return secret
