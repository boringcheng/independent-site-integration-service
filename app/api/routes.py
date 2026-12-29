"""FastAPI 路由：健康检查、Webhook 接收与管理 API。"""

from __future__ import annotations

import json
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.api.deps import get_session, require_api_key
from app.api.schemas import (
    HealthResponse,
    JobResponse,
    TaskCreateRequest,
    TaskResponse,
    WebhookEventResponse,
    WebhookResponse,
)
from app.api.webhook_security import (
    WebhookRequestError,
    WebhookSignatureError,
    get_adapter,
)
from app.config import get_settings
from app.db import ping
from app.repositories.errors import ShopNotFoundError
from app.repositories.jobs import get_job
from app.repositories.shops import get_by_domain, get_shop
from app.repositories.tasks import enqueue, get_task
from app.repositories.webhooks import build_event_key, get_event, ingest_webhook
from app.workers.notify import notify_work_available

router = APIRouter()
SessionDep = Annotated[Session, Depends(get_session)]


@router.get("/healthz", response_model=HealthResponse)
def healthz(request: Request) -> HealthResponse:
    engine: Engine = request.app.state.engine
    try:
        if not ping(engine):
            raise RuntimeError("database ping failed")
    except Exception as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc
    return HealthResponse(status="ok")


@router.post("/webhooks/{platform}", response_model=WebhookResponse)
async def receive_webhook(
    platform: str,
    request: Request,
    session: SessionDep,
) -> WebhookResponse:
    adapter = get_adapter(platform)
    if adapter is None:
        raise HTTPException(status_code=400, detail="unsupported platform")

    raw_body = await request.body()
    settings = get_settings()
    try:
        envelope = adapter.verify_and_parse(
            request.headers,
            raw_body,
            settings.webhook_secret,
        )
    except WebhookSignatureError as exc:
        raise HTTPException(status_code=401, detail="invalid signature") from exc
    except WebhookRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        parsed = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="payload must be an object")
    payload = cast(dict[str, Any], parsed)

    shop = get_by_domain(session, envelope.shop_domain)
    if shop is None:
        raise HTTPException(status_code=404, detail="shop not found")

    event_key, event_key_source = build_event_key(
        envelope.platform_event_id,
        raw_body,
    )
    try:
        result = ingest_webhook(
            session,
            shop_id=shop.id,
            platform=platform,
            event_key=event_key,
            event_key_source=event_key_source,
            topic=envelope.topic,
            payload=payload,
        )
    except ShopNotFoundError as exc:
        raise HTTPException(status_code=404, detail="shop not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    session.commit()
    if not result.duplicate:
        notify_work_available()
    return WebhookResponse(
        event_id=result.event_id,
        task_id=result.task_id,
        duplicate=result.duplicate,
    )


@router.post(
    "/shops/{shop_id}/tasks",
    response_model=TaskResponse,
    status_code=201,
    dependencies=[Depends(require_api_key)],
)
def create_task(
    shop_id: int,
    body: TaskCreateRequest,
    session: SessionDep,
) -> TaskResponse:
    shop = get_shop(session, shop_id)
    if shop is None:
        raise HTTPException(status_code=404, detail="shop not found")

    task = enqueue(
        session,
        shop_id,
        body.task_type,
        body.payload,
        max_attempts=body.max_attempts,
        delay_seconds=body.delay_seconds,
    )
    response = TaskResponse.model_validate(task)
    session.commit()
    notify_work_available()
    return response


@router.get(
    "/tasks/{task_id}",
    response_model=TaskResponse,
    dependencies=[Depends(require_api_key)],
)
def read_task(task_id: int, session: SessionDep) -> TaskResponse:
    task = get_task(session, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return TaskResponse.model_validate(task)


@router.get(
    "/jobs/{job_id}",
    response_model=JobResponse,
    dependencies=[Depends(require_api_key)],
)
def read_job(job_id: int, session: SessionDep) -> JobResponse:
    job = get_job(session, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return JobResponse.model_validate(job)


@router.get(
    "/webhook-events/{event_id}",
    response_model=WebhookEventResponse,
    dependencies=[Depends(require_api_key)],
)
def read_event(
    event_id: int,
    session: SessionDep,
) -> WebhookEventResponse:
    event = get_event(session, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="event not found")
    return WebhookEventResponse.model_validate(event)
