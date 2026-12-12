"""Task 9 / Task 10 验收：TAPD 映射表、同步作业、投影仓储与事件发布。"""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import OutboxEvent, Principal, Ticket
from forgepilot.adapters.errors import DependencyUnavailableError
from forgepilot.adapters.tapd import (
    KNOWN_TAPD_STATUSES,
    LOCAL_TO_TAPD_WHITELIST,
    can_write_back,
    map_tapd_status,
    tapd_value_for,
)
from forgepilot.domain.events.publisher import EventPublisher
from forgepilot.domain.tickets.repository import TicketProjection, TicketRepository
from forgepilot.orchestration.sync.service import SyncService

WORKSPACE_ID = "ws-1"


class StubTapd:
    """假 TAPD 适配器。"""

    def __init__(self, issues: list[dict[str, Any]] | None = None, error: Exception | None = None):
        self._issues = issues or []
        self._error = error
        self.fetch_calls: list[dict[str, Any]] = []
        self.write_back_calls: list[dict[str, Any]] = []

    async def fetch_changed_issues(self, **kwargs: Any) -> Any:
        self.fetch_calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return _Response({"data": self._issues})

    async def update_issue_status(self, **kwargs: Any) -> Any:
        self.write_back_calls.append(kwargs)
        return _Response({"ok": True})


class _Response:
    def __init__(self, body: Any) -> None:
        self.body = body


async def _make_principal(session: AsyncSession, external_id: str = "emp-1") -> uuid.UUID:
    principal_id = uuid.uuid4()
    await session.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=external_id,
            name="测试用户",
            groups=[],
            active=True,
        )
    )
    return principal_id


def _issue(ticket_no: str, status: str, owner: str = "emp-1") -> dict[str, Any]:
    return {
        "id": ticket_no,
        "ticket_no": ticket_no,
        "title": f"工单 {ticket_no}",
        "module": "交易",
        "status": status,
        "owner": owner,
        "workspace_id": WORKSPACE_ID,
    }


# ---------------------------------------------------------------------------
# 验收标准 2：映射表完整覆盖 proposal §2.3.7 的 6 行 TAPD 状态
# ---------------------------------------------------------------------------
def test_mapping_covers_all_design_statuses() -> None:
    assert set(KNOWN_TAPD_STATUSES) == {
        "新建",
        "待处理",
        "已指派",
        "处理中",
        "已解决",
        "待验证",
        "已关闭",
    }
    for status in KNOWN_TAPD_STATUSES:
        result = map_tapd_status(status)
        assert not result.conflict, f"{status} 应有映射"


def test_mapping_rows_match_design() -> None:
    assert map_tapd_status("新建").local_status == "分析中"
    assert map_tapd_status("待处理").local_status == "分析中"
    assert map_tapd_status("已指派").local_status == "分析中"
    assert map_tapd_status("处理中").local_status == "分析中"
    assert map_tapd_status("已解决").local_status == "待评审"
    assert map_tapd_status("待验证").local_status == "待评审"
    assert map_tapd_status("已关闭").local_status == "已完成"


def test_processing_is_external_execution_when_locally_fixing() -> None:
    result = map_tapd_status("处理中", local_status="修复中")
    assert result.local_status == "修复中"
    assert result.external_execution is True


# ---------------------------------------------------------------------------
# 验收标准 3：未收录状态落入冲突分支
# ---------------------------------------------------------------------------
def test_unknown_status_is_conflict_not_silent_mapping() -> None:
    result = map_tapd_status("已重新打开")
    assert result.conflict is True
    assert result.local_status is None
    assert result.should_update is False


# ---------------------------------------------------------------------------
# 验收标准 4：回写白名单只有 4 个值
# ---------------------------------------------------------------------------
def test_write_back_whitelist_has_exactly_four_values() -> None:
    assert {"待修复·已就绪", "修复中", "待评审", "已完成"} == LOCAL_TO_TAPD_WHITELIST
    assert len(LOCAL_TO_TAPD_WHITELIST) == 4


@pytest.mark.parametrize("status", ["分析中", "待修复·待补充", "失败", "已完成"])
def test_non_whitelisted_status_is_not_written_back(status: str) -> None:
    if status == "已完成":
        assert can_write_back(status) is True
        return
    assert can_write_back(status) is False
    assert tapd_value_for(status) is None


def test_whitelisted_status_maps_to_tapd_value() -> None:
    assert tapd_value_for("待修复·已就绪") == "已指派"
    assert tapd_value_for("修复中") == "处理中"
    assert tapd_value_for("待评审") == "待验证"
    assert tapd_value_for("已完成") == "已关闭"


# ---------------------------------------------------------------------------
# 验收标准 5：回写携带 ForgePilot 任务号
# ---------------------------------------------------------------------------
async def test_write_back_carries_task_number(db_session: AsyncSession) -> None:
    stub = StubTapd()
    service = SyncService(db_session, stub, workspace_id=WORKSPACE_ID)  # type: ignore[arg-type]

    written = await service.write_back_status(
        issue_id="FP-1", local_status="待评审", forgepilot_task_no="FP-1/round-1"
    )
    assert written is True
    assert stub.write_back_calls[0]["forgepilot_task_no"] == "FP-1/round-1"
    assert stub.write_back_calls[0]["status"] == "待验证"

    skipped = await service.write_back_status(
        issue_id="FP-1", local_status="分析中", forgepilot_task_no="FP-1/round-1"
    )
    assert skipped is False
    assert len(stub.write_back_calls) == 1, "非白名单状态不得回写"


# ---------------------------------------------------------------------------
# 验收标准 1/6/7/8：同步作业行为
# ---------------------------------------------------------------------------
async def test_sync_creates_projection_and_event(db_session: AsyncSession) -> None:
    await _make_principal(db_session)
    stub = StubTapd([_issue("FP-100", "新建")])
    service = SyncService(db_session, stub, workspace_id=WORKSPACE_ID)  # type: ignore[arg-type]

    report = await service.sync()

    assert report.ok is True
    assert report.updated == 1
    assert report.conflicts == ()

    ticket = (
        await db_session.execute(
            select(Ticket.id, Ticket.status, Ticket.tapd_status_raw).where(
                Ticket.ticket_no == "FP-100"
            )
        )
    ).one()
    assert ticket.status == "分析中"
    assert ticket.tapd_status_raw == "新建", "必须保留 TAPD 原始状态"

    events = (
        await db_session.execute(
            select(OutboxEvent.type).where(OutboxEvent.aggregate_id == str(ticket.id))
        )
    ).all()
    assert [row.type for row in events] == ["ticket.synced"]


async def test_sync_failure_keeps_existing_projection_queryable(
    db_session: AsyncSession,
) -> None:
    """TAPD 不可用时降级：已有投影仍可查询，失败被记录。"""
    await _make_principal(db_session)
    ok_stub = StubTapd([_issue("FP-200", "新建")])
    service = SyncService(db_session, ok_stub, workspace_id=WORKSPACE_ID)  # type: ignore[arg-type]
    await service.sync()

    broken = StubTapd(error=DependencyUnavailableError("TAPD 挂了"))
    service = SyncService(db_session, broken, workspace_id=WORKSPACE_ID)  # type: ignore[arg-type]
    report = await service.sync()

    assert report.ok is False
    assert report.degraded is True
    assert report.failures
    ticket = (
        await db_session.execute(select(Ticket.status).where(Ticket.ticket_no == "FP-200"))
    ).one()
    assert ticket.status == "分析中", "同步失败不得破坏已有投影"


async def test_closed_in_review_is_conflict_not_auto_change(
    db_session: AsyncSession,
) -> None:
    """TAPD 已关闭而本地在待评审 → 不自动改本地状态，记冲突。"""
    principal_id = await _make_principal(db_session)
    ticket_id = uuid.uuid4()
    await db_session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no="FP-300",
            title="冲突单",
            module="交易",
            status="待评审",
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
    stub = StubTapd([_issue("FP-300", "已关闭")])
    service = SyncService(db_session, stub, workspace_id=WORKSPACE_ID)  # type: ignore[arg-type]

    report = await service.sync()

    assert len(report.conflicts) == 1
    assert report.conflicts[0].ticket_no == "FP-300"
    ticket = (await db_session.execute(select(Ticket.status).where(Ticket.id == ticket_id))).one()
    assert ticket.status == "待评审", "冲突时不得自动改本地状态"


async def test_unknown_tapd_status_produces_conflict(db_session: AsyncSession) -> None:
    await _make_principal(db_session)
    stub = StubTapd([_issue("FP-400", "某个没收录的状态")])
    service = SyncService(db_session, stub, workspace_id=WORKSPACE_ID)  # type: ignore[arg-type]

    report = await service.sync()

    assert len(report.conflicts) == 1
    assert "未收录" in report.conflicts[0].reason
    assert report.updated == 0


async def test_closed_marks_external_closed(db_session: AsyncSession) -> None:
    """TAPD 侧关闭 → 本地标 external_closed，不再参与调度。"""
    await _make_principal(db_session)
    stub = StubTapd([_issue("FP-500", "已关闭")])
    service = SyncService(db_session, stub, workspace_id=WORKSPACE_ID)  # type: ignore[arg-type]

    report = await service.sync()

    assert report.updated == 1
    ticket = (
        await db_session.execute(
            select(Ticket.status, Ticket.external_closed).where(Ticket.ticket_no == "FP-500")
        )
    ).one()
    assert ticket.external_closed is True
    assert ticket.status == "已完成"


async def test_resolved_moves_local_to_in_review(db_session: AsyncSession) -> None:
    """TAPD 已解决 → 本地待评审（经状态机的外部流转通道）。"""
    principal_id = await _make_principal(db_session)
    ticket_id = uuid.uuid4()
    await db_session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no="FP-600",
            title="待解决单",
            module="交易",
            status="分析中",
            owner_principal_id=principal_id,
            triage_state="ready",
            triage_gaps=[],
            current_round=0,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            version=1,
        )
    )
    stub = StubTapd([_issue("FP-600", "已解决")])
    service = SyncService(db_session, stub, workspace_id=WORKSPACE_ID)  # type: ignore[arg-type]

    report = await service.sync()

    assert report.conflicts == ()
    ticket = (await db_session.execute(select(Ticket.status).where(Ticket.id == ticket_id))).one()
    assert ticket.status == "待评审"


# ---------------------------------------------------------------------------
# 验收标准：仓储与事件发布（Task 10）
# ---------------------------------------------------------------------------
async def test_event_envelope_has_seven_fields(db_session: AsyncSession) -> None:
    publisher = EventPublisher(db_session)
    envelope = await publisher.publish(
        event_type="ticket.synced",
        aggregate_type="ticket",
        aggregate_id="FP-700",
        payload={"ticket_id": "FP-700"},
    )
    payload = envelope.to_payload()
    assert set(payload) == {
        "event_id",
        "type",
        "version",
        "occurred_at",
        "aggregate",
        "payload",
        "trace_id",
    }
    assert set(payload["aggregate"]) == {"type", "id"}

    row = (
        await db_session.execute(
            select(OutboxEvent.published_at, OutboxEvent.event_id).where(
                OutboxEvent.event_id == envelope.event_id
            )
        )
    ).one()
    assert row.published_at is None, "未投递的事件 published_at 必须为 NULL"


async def test_version_increments_on_every_write(db_session: AsyncSession) -> None:
    owner_id = await _make_principal(db_session)
    repository = TicketRepository(db_session)
    projection = TicketProjection(
        ticket_no="FP-800",
        title="标题",
        module="模块",
        status="分析中",
        owner_external_id="emp-1",
        tapd_status_raw="新建",
    )
    ticket_id = await repository.upsert_projection(projection, owner_principal_id=owner_id)
    record = await repository.get(ticket_id)
    assert record is not None
    first = record.version
    assert first == 1

    await repository.upsert_projection(
        TicketProjection(
            ticket_no="FP-800",
            title="新标题",
            module="模块",
            status="分析中",
            owner_external_id="emp-1",
            tapd_status_raw="已指派",
        ),
        owner_principal_id=owner_id,
    )
    record = await repository.get(ticket_id)
    assert record is not None
    second = record.version
    assert second == 2, "每次写入 version 必须自增"


async def test_rollback_leaves_status_unchanged(migrated_database: str) -> None:
    """outbox 写入失败时，工单状态不得变更（同一事务）。

    做法：先提交工单，再在**新事务**里跑状态机，并在 outbox 写入处注入失败。
    """
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from forgepilot.domain.tickets.state_machine import TicketStateMachine

    engine = create_async_engine(migrated_database)

    def _fail_outbox(
        conn: Any,
        clauseelement: Any,
        multiparams: Any,
        params: Any,
        execution_options: Any,
    ) -> None:
        # before_execute 挂在同步引擎上，监听器必须是同步函数
        table = getattr(clauseelement, "table", None)
        if table is not None and table.name == "outbox_events":
            raise RuntimeError("模拟 outbox 写入失败")

    async with engine.connect() as conn:
        setup = await conn.begin()
        owner_id = uuid.uuid4()
        ticket_id = uuid.uuid4()
        await conn.execute(
            insert(Principal).values(
                id=owner_id,
                external_id=f"ext-{owner_id}",
                name="测试",
                groups=[],
                active=True,
            )
        )
        await conn.execute(
            insert(Ticket).values(
                id=ticket_id,
                ticket_no="FP-900",
                title="回滚单",
                module="模块",
                status="待修复·已就绪",
                owner_principal_id=owner_id,
                triage_state="ready",
                triage_gaps=[],
                current_round=0,
                auto_fix_eligible=False,
                external_closed=False,
                external_merged=False,
                version=1,
            )
        )
        await setup.commit()

        work = await conn.begin()
        event.listen(engine.sync_engine, "before_execute", _fail_outbox)
        try:
            session = AsyncSession(bind=conn, expire_on_commit=False)
            machine = TicketStateMachine(session)
            with pytest.raises(RuntimeError, match="模拟 outbox 写入失败"):
                await machine.execute(
                    ticket_id=ticket_id, command="start_repair", params={"env": "vm"}
                )
            await session.rollback()
        finally:
            event.remove(engine.sync_engine, "before_execute", _fail_outbox)
            await work.rollback()

        status_after = (
            await conn.execute(select(Ticket.status).where(Ticket.id == ticket_id))
        ).one()
        assert status_after.status == "待修复·已就绪", "回滚后状态必须保持原样"
        version_after = (
            await conn.execute(select(Ticket.version).where(Ticket.id == ticket_id))
        ).one()
        assert version_after.version == 1, "回滚后版本不得自增"

        # 本用例跨事务提交过工单，因此必须自己清理 ——
        # 否则残留的工单会污染任何扫描全表的用例（如 Task 36 的对账作业）
        await conn.execute(delete(Ticket).where(Ticket.id == ticket_id))
        await conn.execute(delete(Principal).where(Principal.id == owner_id))
        await conn.commit()

    await engine.dispose()


async def test_ticket_not_found_is_404(db_session: AsyncSession) -> None:
    from forgepilot.domain.errors import TicketNotFoundError
    from forgepilot.domain.tickets.state_machine import TicketStateMachine

    machine = TicketStateMachine(db_session)
    with pytest.raises(TicketNotFoundError):
        await machine.execute(ticket_id=uuid.uuid4(), command="start_repair")


# ---------------------------------------------------------------------------
# 性能基线（PERF-01：增量同步 1000 张 P95 ≤ 10s）
# ---------------------------------------------------------------------------
@pytest.mark.perf
async def test_incremental_sync_of_1000_tickets(db_session: AsyncSession) -> None:
    await _make_principal(db_session)
    issues = [_issue(f"FP-{index:04d}", "新建") for index in range(1000)]
    stub = StubTapd(issues)
    service = SyncService(db_session, stub, workspace_id=WORKSPACE_ID)  # type: ignore[arg-type]

    started = time.perf_counter()
    report = await service.sync()
    elapsed = time.perf_counter() - started

    assert report.updated == 1000
    assert elapsed < 10.0, f"1000 张增量同步耗时 {elapsed:.2f}s，超过 10s"
