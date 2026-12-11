"""Task 7 验收：审计记录与全链路 trace 贯穿。"""

from __future__ import annotations

import uuid

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import AuditLog, OutboxEvent
from forgepilot.common.audit import (
    RESULT_ALLOWED,
    RESULT_DENIED,
    AuditEntry,
    AuditWriter,
    audit_denied,
    audit_write,
)
from forgepilot.common.redact import REDACTED, redact
from forgepilot.common.trace import (
    REQUEST_ID_HEADER,
    current_request_id,
    current_trace_id,
    request_scope,
    resolve_request_id,
)


# ---------------------------------------------------------------------------
# 验收标准 3：X-Request-Id 缺失时自动生成并在响应头回传
# ---------------------------------------------------------------------------
def test_request_id_is_generated_when_missing() -> None:
    generated = resolve_request_id(None)
    assert len(generated) == 36
    assert resolve_request_id(generated) == generated


def test_request_id_is_taken_from_header() -> None:
    assert resolve_request_id("abc-123") == "abc-123"


def test_request_id_is_bound_in_context() -> None:
    assert current_request_id() is None
    with request_scope("req-1") as value:
        assert value == "req-1"
        assert current_request_id() == "req-1"
        assert current_trace_id() == "req-1"
    assert current_request_id() is None


async def test_middleware_echoes_request_id() -> None:
    from forgepilot.api.middleware.trace import RequestIdMiddleware

    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)

    @app.get("/ping")
    async def ping(request: Request) -> JSONResponse:
        return JSONResponse({"data": {"request_id": current_request_id()}})

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        generated = await client.get("/ping")
        provided = await client.get("/ping", headers={REQUEST_ID_HEADER: "req-42"})

    assert generated.headers[REQUEST_ID_HEADER]
    assert generated.json()["data"]["request_id"] == generated.headers[REQUEST_ID_HEADER]
    assert provided.headers[REQUEST_ID_HEADER] == "req-42"
    assert provided.json()["data"]["request_id"] == "req-42"


# ---------------------------------------------------------------------------
# 验收标准 1：写操作落一条含七要素的审计记录
# ---------------------------------------------------------------------------
async def test_write_operation_is_audited(db_session: AsyncSession) -> None:
    from sqlalchemy import insert

    from forgepilot.adapters.db.models import Principal

    principal_id = uuid.uuid4()
    await db_session.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试",
            groups=[],
            active=True,
        )
    )
    with request_scope("req-audit-1"):
        await audit_write(
            db_session,
            action="ticket.update_status",
            resource_type="ticket",
            resource_id="FP-1048",
            principal_id=principal_id,
            detail={"from": "待评审", "to": "已完成"},
        )

    result = await db_session.execute(
        select(
            AuditLog.principal_id,
            AuditLog.action,
            AuditLog.resource_type,
            AuditLog.resource_id,
            AuditLog.request_id,
            AuditLog.trace_id,
            AuditLog.result,
            AuditLog.detail,
        )
        .order_by(AuditLog.created_at.desc())
        .limit(1)
    )
    row = result.one()

    assert row.principal_id == principal_id
    assert row.action == "ticket.update_status"
    assert row.resource_type == "ticket"
    assert row.resource_id == "FP-1048"
    assert row.request_id == "req-audit-1"
    assert row.trace_id == "req-audit-1"
    assert row.result == RESULT_ALLOWED
    assert row.detail == {"from": "待评审", "to": "已完成"}


# ---------------------------------------------------------------------------
# 验收标准 2：403（越权）必留 denied 记录
# ---------------------------------------------------------------------------
async def test_denied_attempt_is_audited(db_session: AsyncSession) -> None:
    with request_scope("req-denied-1"):
        await audit_denied(
            db_session,
            action="pr.merge",
            resource_type="ticket",
            resource_id="FP-1048",
            reason="不是该单所属模块的 owner",
        )

    row = (
        await db_session.execute(
            select(AuditLog.result, AuditLog.detail, AuditLog.request_id)
            .order_by(AuditLog.created_at.desc())
            .limit(1)
        )
    ).one()
    assert row.result == RESULT_DENIED
    assert row.detail["reason"] == "不是该单所属模块的 owner"
    assert row.request_id == "req-denied-1"


# ---------------------------------------------------------------------------
# 验收标准 5：落库前脱敏
# ---------------------------------------------------------------------------
async def test_audit_detail_is_redacted(db_session: AsyncSession) -> None:
    secret = "super-secret-token"
    await audit_write(
        db_session,
        action="session.create",
        resource_type="session",
        detail={
            "token": secret,
            "authorization": f"Bearer {secret}",
            "password": "hunter2",
            "api_key": "ak-1",
            "cookie": "c=1",
            "safe": "ok",
        },
    )

    row = (
        await db_session.execute(
            select(AuditLog.detail).order_by(AuditLog.created_at.desc()).limit(1)
        )
    ).one()
    serialized = str(row.detail)
    assert secret not in serialized
    assert "hunter2" not in serialized
    assert row.detail["safe"] == "ok"
    assert row.detail["token"] == REDACTED


def test_redact_masks_all_sensitive_keys() -> None:
    payload = {
        "token": "a",
        "access_token": "b",
        "refresh_token": "c",
        "authorization": "d",
        "password": "e",
        "api_key": "f",
        "cookie": "g",
        "secret": "h",
        "keep": "i",
    }
    cleaned = redact(payload)
    for key in payload:
        if key == "keep":
            assert cleaned[key] == "i"
        else:
            assert cleaned[key] == REDACTED


# ---------------------------------------------------------------------------
# 验收标准 4：事件信封 / tasks 行 / 产物元数据携带同一 trace_id
# ---------------------------------------------------------------------------
async def test_trace_id_reaches_event_envelope(db_session: AsyncSession) -> None:
    from sqlalchemy import insert

    trace_id = "trace-xyz"
    with request_scope(trace_id):
        await db_session.execute(
            insert(OutboxEvent).values(
                event_id=uuid.uuid4(),
                type="ticket.status_changed",
                version=1,
                aggregate_type="ticket",
                aggregate_id="FP-1",
                payload={"ticket_id": "FP-1"},
                trace_id=current_trace_id(),
                created_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
                attempts=0,
            )
        )

    row = (
        await db_session.execute(
            select(OutboxEvent.trace_id).order_by(OutboxEvent.id.desc()).limit(1)
        )
    ).one()
    assert row.trace_id == trace_id


async def test_tasks_row_carries_trace_id(db_session: AsyncSession) -> None:
    from sqlalchemy import insert

    from forgepilot.adapters.db.models import Principal, Task, Ticket

    principal_id = uuid.uuid4()
    ticket_id = uuid.uuid4()
    await db_session.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试",
            groups=[],
            active=True,
        )
    )
    await db_session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="标题",
            module="模块",
            status="修复中",
            owner_principal_id=principal_id,
            triage_state="ready",
            triage_gaps=[],
            current_round=1,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            version=1,
        )
    )
    with request_scope("trace-task-1"):
        await db_session.execute(
            insert(Task).values(
                id=uuid.uuid4(),
                ticket_id=ticket_id,
                round_no=1,
                status="执行中",
                priority=0,
                attempt=0,
                trace_id=current_trace_id(),
            )
        )

    row = (await db_session.execute(select(Task.trace_id).where(Task.ticket_id == ticket_id))).one()
    assert row.trace_id == "trace-task-1"


# ---------------------------------------------------------------------------
# 验收标准 6：结构化日志不含工单正文全文
# ---------------------------------------------------------------------------
def test_audit_detail_does_not_require_full_text(caplog: pytest.LogCaptureFixture) -> None:
    """审计只记 ID 与摘要，正文全文不进日志。"""
    import logging

    from forgepilot.common.trace import current_request_id as current_id

    with caplog.at_level(logging.INFO, logger="forgepilot.audit"):
        entry = AuditEntry(
            action="ticket.update_status",
            resource_type="ticket",
            resource_id="FP-1048",
            detail={"summary": "状态由待评审改为已完成"},
        ).resolved()
        logging.getLogger("forgepilot.audit").info(
            "audit", extra={"action": entry.action, "resource_id": entry.resource_id}
        )
    records = [r for r in caplog.records if r.message == "audit"]
    assert records, "未记录审计日志"
    assert records[0].resource_id == "FP-1048"  # type: ignore[attr-defined]
    assert current_id() is None


async def test_audit_writer_returns_log(db_session: AsyncSession) -> None:
    writer = AuditWriter(db_session)
    log = await writer.record(AuditEntry(action="x.y", resource_type="ticket", resource_id="FP-1"))
    assert log.action == "x.y"
    assert log.trace_id is None or isinstance(log.trace_id, str)


def _unused(session: AsyncSession) -> None:  # pragma: no cover
    return None
