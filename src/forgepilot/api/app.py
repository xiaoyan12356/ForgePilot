"""FastAPI 应用工厂（接入层 M1 的装配入口）。

中间件顺序：**请求 ID 在最外层**，这样后面的所有日志、审计、事件都带着同一个
trace_id（design §7.1）。
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from forgepilot.adapters.db.session import create_engine, create_session_factory
from forgepilot.agent.classifier import ModelIntentClassifier
from forgepilot.api.errors import register_error_handlers
from forgepilot.api.middleware.idempotency import IdempotencyMiddleware
from forgepilot.api.middleware.trace import RequestIdMiddleware
from forgepilot.api.routes import agent as agent_routes
from forgepilot.api.routes import authz as authz_routes
from forgepilot.api.routes import commands as commands_routes
from forgepilot.api.routes import dev_auth as dev_auth_routes
from forgepilot.api.routes import evidence as evidence_routes
from forgepilot.api.routes import experience as experience_routes
from forgepilot.api.routes import health as health_routes
from forgepilot.api.routes import notifications as notifications_routes
from forgepilot.api.routes import opinions as opinions_routes
from forgepilot.api.routes import pr_merge as pr_merge_routes
from forgepilot.api.routes import prs as prs_routes
from forgepilot.api.routes import rounds as rounds_routes
from forgepilot.api.routes import tasks as tasks_routes
from forgepilot.api.routes import tickets as tickets_routes
from forgepilot.api.routes.dev_auth import DEV_LOGIN_ENV

#: 基础路径（design §3.1.1）
API_PREFIX = "/api/v1"

#: 只读但用 POST 的接口 —— design §3.1.4 只要求「写接口」带幂等键，
#: 查询接口带幂等键反而会把读操作记进幂等表。
IDEMPOTENCY_EXEMPT_PATHS = (
    f"{API_PREFIX}/authz/check",
    f"{API_PREFIX}/authz/check/batch",
    # 认证类接口不是业务写操作 —— 换一张令牌不该进幂等表
    f"{API_PREFIX}/auth/dev-login",
)


def load_local_env() -> None:
    """把 ``.env.local`` / ``.env`` 里的变量装进环境（**不覆盖**已设的）。

    这两个文件都被 gitignore 忽略 —— 本地密钥只落在本机，不入库。
    """
    for name in (".env.local", ".env"):
        path = Path(name)
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, value = stripped.partition("=")
            os.environ.setdefault(key.strip(), value.strip())


def create_app(
    *,
    engine: AsyncEngine | None = None,
    session_factory: async_sessionmaker[Any] | None = None,
    idempotency_wait_seconds: float = 5.0,
    verification_runner: Any | None = None,
    intent_classifier: Any | None = None,
    dev_login: bool | None = None,
) -> FastAPI:
    """创建应用。

    ``engine`` / ``session_factory`` 可注入 —— 测试用注入的，生产用默认连接串。
    """
    load_local_env()
    app = FastAPI(title="ForgePilot Backend", version="0.1.0")

    if session_factory is None:
        engine = engine or create_engine()
        session_factory = create_session_factory(engine)
    app.state.session_factory = session_factory
    app.state.engine = engine
    # 「仅重跑验证」的执行端（跑固定用例的那一端）—— 由宿主注入，接入层不自己连 CI
    app.state.verification_runner = verification_runner
    # M9 的意图分类器（模型适配器）—— 没注入且环境变量里没配模型时，
    # M9 降级为只读能力并明确告知（Task 31 验收标准 8）
    if intent_classifier is None:
        intent_classifier = ModelIntentClassifier.from_env()
    app.state.intent_classifier = intent_classifier

    # 开发登录（仅本地演示）—— 默认**不注册**。忘了关就是一个公开的认证旁路。
    if dev_login is None:
        dev_login = os.environ.get(DEV_LOGIN_ENV) == "1"
    if dev_login:
        app.include_router(dev_auth_routes.router, prefix=API_PREFIX)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        yield
        owned = getattr(application.state, "engine", None)
        if owned is not None:
            await owned.dispose()
        classifier = getattr(application.state, "intent_classifier", None)
        closer = getattr(classifier, "aclose", None)
        if closer is not None:
            await closer()

    app.router.lifespan_context = lifespan

    # 请求 ID 必须最外层：里层的日志/审计/事件都要拿到同一个 trace_id
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(
        IdempotencyMiddleware,
        session_factory=session_factory,
        wait_seconds=idempotency_wait_seconds,
        excluded_paths=IDEMPOTENCY_EXEMPT_PATHS,
    )

    # 基础路径 /api/v1（design §3.1.1）
    app.include_router(authz_routes.router, prefix=API_PREFIX)
    app.include_router(opinions_routes.router, prefix=API_PREFIX)
    app.include_router(tickets_routes.router, prefix=API_PREFIX)
    app.include_router(tasks_routes.router, prefix=API_PREFIX)
    app.include_router(commands_routes.router, prefix=API_PREFIX)
    app.include_router(prs_routes.router, prefix=API_PREFIX)
    app.include_router(pr_merge_routes.router, prefix=API_PREFIX)
    app.include_router(rounds_routes.router, prefix=API_PREFIX)
    app.include_router(evidence_routes.router, prefix=API_PREFIX)
    app.include_router(agent_routes.router, prefix=API_PREFIX)
    app.include_router(experience_routes.router, prefix=API_PREFIX)
    app.include_router(notifications_routes.router, prefix=API_PREFIX)
    # 健康与指标探针（design §7.2）：/healthz / /readyz / /healthz/deep / /metrics
    # 健康探针不带前缀 —— 探针地址由编排系统直接访问，不经网关
    app.include_router(health_routes.router)

    # 错误体统一成 design §3.1.6 的形状
    register_error_handlers(app)

    return app
