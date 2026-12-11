"""Task 34 验收：健康探针、结构化日志、指标与 trace 贯穿。"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.common.observability.logging import LOG_FIELDS, JsonFormatter, log_event
from forgepilot.common.observability.metrics import (
    TASK_STEP_DURATION,
    observe_step,
    render_prometheus,
)
from forgepilot.common.observability.tracing import (
    TRACEPARENT_HEADER,
    current_trace_id,
    inject_trace_headers,
)
from forgepilot.common.trace import request_scope


def build_app(session_factory: Any) -> FastAPI:
    from forgepilot.api.routes import health

    app = FastAPI()
    app.state.session_factory = session_factory
    app.include_router(health.router)
    return app


# ---------------------------------------------------------------------------
# 验收标准 1：/healthz 存活；/readyz 检查 DB + outbox + KMS
# ---------------------------------------------------------------------------
async def test_healthz_is_liveness(migrated_database: str) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from forgepilot.adapters.db.session import create_session_factory

    engine = create_async_engine(migrated_database)
    try:
        app = build_app(create_session_factory(engine))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/healthz")
        assert response.status_code == 200
        assert response.json()["data"]["status"] == "alive"
    finally:
        await engine.dispose()


async def test_readyz_checks_database_outbox_and_kms(migrated_database: str) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from forgepilot.adapters.db.session import create_session_factory

    engine = create_async_engine(migrated_database)
    try:
        app = build_app(create_session_factory(engine))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/readyz")
        assert response.status_code == 200
        checks = {item["name"]: item for item in response.json()["data"]["checks"]}
        assert set(checks) == {"database", "outbox", "kms"}
        assert all(item["ok"] for item in checks.values())
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 验收标准 2：/healthz/deep 返回适配器熔断状态矩阵
# ---------------------------------------------------------------------------
async def test_healthz_deep_reports_adapter_circuit_states(migrated_database: str) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    from forgepilot.adapters.db.session import create_session_factory
    from forgepilot.adapters.errors import DependencyUnavailableError
    from forgepilot.adapters.git import GitAdapter

    engine = create_async_engine(migrated_database)
    try:
        app = build_app(create_session_factory(engine))

        class Broken:
            async def request(self, *args: Any, **kwargs: Any) -> Any:
                raise DependencyUnavailableError("挂了")

        git = GitAdapter(base_url="http://git.test", transport=Broken())
        for _ in range(6):
            with pytest.raises(Exception):  # noqa: B017, PT011
                await git.create_branch(project="p", branch="b", base_commit="c")
        app.state.adapters = {"git": git}

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/healthz/deep")

        adapters = response.json()["data"]["adapters"]
        assert "git" in adapters
        assert adapters["git"]["circuit_state"] == "open"
        assert adapters["git"]["healthy"] is False
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 验收标准 3：适配器熔断不导致 /readyz 失败（降级不摘流量）
# ---------------------------------------------------------------------------
async def test_open_circuit_does_not_fail_readyz(migrated_database: str) -> None:
    """熔断是适配器级的事，不该把整个 API 摘掉（design §7.2）。"""
    from sqlalchemy.ext.asyncio import create_async_engine

    from forgepilot.adapters.db.session import create_session_factory
    from forgepilot.adapters.errors import DependencyUnavailableError
    from forgepilot.adapters.git import GitAdapter

    engine = create_async_engine(migrated_database)
    try:
        app = build_app(create_session_factory(engine))

        class Broken:
            async def request(self, *args: Any, **kwargs: Any) -> Any:
                raise DependencyUnavailableError("挂了")

        git = GitAdapter(base_url="http://git.test", transport=Broken())
        for _ in range(6):
            with pytest.raises(Exception):  # noqa: B017, PT011
                await git.create_branch(project="p", branch="b", base_commit="c")
        app.state.adapters = {"git": git}

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/readyz")
        assert response.status_code == 200, "适配器熔断不得让 /readyz 失败"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 验收标准 4/6：结构化日志字段统一，且不含正文
# ---------------------------------------------------------------------------
def test_structured_log_fields_are_fixed(caplog: pytest.LogCaptureFixture) -> None:
    records: list[dict[str, Any]] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(json.loads(JsonFormatter().format(record)))

    logger = logging.getLogger("forgepilot.test")
    logger.addHandler(Capture())
    logger.setLevel(logging.INFO)
    try:
        with request_scope("trace-1"):
            log_event(
                logger,
                "task.step.completed",
                ticket_no="FP-1048",
                round_no=2,
                task_id="task-1",
                module="forgepilot.host",
                error_code=None,
            )
    finally:
        logger.handlers.clear()

    assert records
    payload = records[0]
    assert set(payload) == set(LOG_FIELDS)
    assert payload["trace_id"] == "trace-1"
    assert payload["ticket_no"] == "FP-1048"
    assert payload["event"] == "task.step.completed"


def test_logs_never_contain_ticket_body(caplog: pytest.LogCaptureFixture) -> None:
    """正文不进日志：只记 ID 与摘要（design §5.4）。"""
    logger = logging.getLogger("forgepilot.test.body")
    with caplog.at_level(logging.INFO, logger="forgepilot.test.body"):
        log_event(logger, "ticket.updated", ticket_no="FP-1048")
    assert caplog.records
    record = caplog.records[0]
    # 结构化字段挂在 LogRecord 上；正文不出现
    assert record.ticket_no == "FP-1048"  # type: ignore[attr-defined]
    assert "正文" not in record.getMessage()
    assert "正文" not in caplog.text


# ---------------------------------------------------------------------------
# 验收标准 5：指标可按 ticket_no 查出一条任务的耗时分解
# ---------------------------------------------------------------------------
def test_task_step_metrics_are_queryable_by_ticket_no() -> None:
    observe_step("FP-2001", 1, "定位原因", 3.5)
    observe_step("FP-2001", 1, "修改代码", 12.0)

    rendered = render_prometheus()
    assert 'ticket_no="FP-2001"' in rendered
    assert "定位原因" in rendered
    assert "修改代码" in rendered
    assert TASK_STEP_DURATION is not None


# ---------------------------------------------------------------------------
# 验收标准 7：trace_id 跨进程不断链
# ---------------------------------------------------------------------------
def test_trace_headers_are_injectable_and_extractable() -> None:
    with request_scope("trace-abc"):
        headers = inject_trace_headers()
    assert TRACEPARENT_HEADER in headers
    assert "trace-abc" in headers[TRACEPARENT_HEADER]


def test_current_trace_id_falls_back_to_request_id() -> None:
    with request_scope("trace-fallback"):
        assert current_trace_id() == "trace-fallback"


def test_session_fixture_is_available(db_session: AsyncSession) -> None:
    """顺带确认数据库夹具链路正常。"""
    assert db_session is not None
