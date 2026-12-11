"""FastAPI 应用工厂（接入层 M1 的装配入口）。

中间件顺序：**请求 ID 在最外层**，这样后面的所有日志、审计、事件都带着同一个
trace_id（design §7.1）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from forgepilot.adapters.db.session import create_engine, create_session_factory
from forgepilot.api.middleware.idempotency import IdempotencyMiddleware
from forgepilot.api.middleware.trace import RequestIdMiddleware
from forgepilot.api.routes import authz as authz_routes
from forgepilot.api.routes import health as health_routes
from forgepilot.api.routes import opinions as opinions_routes


def create_app(
    *,
    engine: AsyncEngine | None = None,
    session_factory: async_sessionmaker[Any] | None = None,
    idempotency_wait_seconds: float = 5.0,
) -> FastAPI:
    """创建应用。

    ``engine`` / ``session_factory`` 可注入 —— 测试用注入的，生产用默认连接串。
    """
    app = FastAPI(title="ForgePilot Backend", version="0.1.0")

    if session_factory is None:
        engine = engine or create_engine()
        session_factory = create_session_factory(engine)
    app.state.session_factory = session_factory
    app.state.engine = engine

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        yield
        owned = getattr(application.state, "engine", None)
        if owned is not None:
            await owned.dispose()

    app.router.lifespan_context = lifespan

    # 请求 ID 必须最外层：里层的日志/审计/事件都要拿到同一个 trace_id
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(
        IdempotencyMiddleware,
        session_factory=session_factory,
        wait_seconds=idempotency_wait_seconds,
    )

    app.include_router(authz_routes.router)
    app.include_router(opinions_routes.router)
    # 健康与指标探针（design §7.2）：/healthz / /readyz / /healthz/deep / /metrics
    app.include_router(health_routes.router)

    return app
