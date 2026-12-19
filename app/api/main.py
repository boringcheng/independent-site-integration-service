"""FastAPI 应用入口。

本地启动：
    uvicorn app.api.main:app --reload
"""

from __future__ import annotations

from fastapi import FastAPI
from sqlalchemy.engine import Engine

from app.api.routes import router
from app.config import get_settings
from app.db import build_engine


def create_app(engine: Engine | None = None) -> FastAPI:
    """创建应用；测试可注入独立 Engine，生产从配置构建。"""
    application = FastAPI(title=get_settings().app_name)
    application.state.engine = engine if engine is not None else build_engine()
    application.include_router(router)
    return application


app = create_app()
