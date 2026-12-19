"""FastAPI 依赖：数据库会话与管理 API 鉴权。"""

from __future__ import annotations

import secrets
from collections.abc import Iterator

from fastapi import Header, HTTPException, Request
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.config import get_settings


def get_session(request: Request) -> Iterator[Session]:
    engine: Engine = request.app.state.engine
    with Session(engine) as session:
        yield session


def require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
) -> None:
    expected = get_settings().api_key
    if x_api_key is None or not secrets.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="invalid api key")
