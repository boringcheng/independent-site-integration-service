"""FastAPI 请求与响应模型。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class HealthResponse(BaseModel):
    status: str


class TaskCreateRequest(BaseModel):
    task_type: str = Field(min_length=1, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)
    max_attempts: int = Field(default=3, gt=0)
    delay_seconds: float = Field(default=0.0, ge=0)


class TaskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    shop_id: int
    task_type: str
    status: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int
    available_at: datetime
    run_epoch: int
    last_error: str | None
    created_at: datetime
    updated_at: datetime


class JobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    shop_id: int
    queue_id: int | None
    job_type: str
    status: str
    total_chunks: int
    finished_chunks: int
    failed_chunks: int
    created_at: datetime
    finished_at: datetime | None
    published_at: datetime | None


class WebhookEventResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    shop_id: int
    platform: str
    event_key: str
    event_key_source: str
    topic: str
    payload: dict[str, Any]
    task_id: int | None
    received_at: datetime


class WebhookResponse(BaseModel):
    event_id: int
    task_id: int | None
    duplicate: bool
