"""Task 17 验收：初筛抽取、就绪判定、缺口清单、事件与竞态作废。"""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import OutboxEvent, Principal, Ticket
from forgepilot.adapters.errors import BadDataError
from forgepilot.adapters.schemas import TriageExtraction
from forgepilot.orchestration.triage.prompts import (
    GAP_REASONS,
    TRIAGE_FIELDS,
    TicketSnapshot,
    build_triage_messages,
)
from forgepilot.orchestration.triage.service import (
    FAILURE_KIND_SYSTEM,
    TRIAGED_EVENT,
    TriageService,
)


class StubModel:
    """假模型：按队列返回预置的抽取结果，或抛坏数据异常。"""

    def __init__(self, *results: dict[str, Any] | Exception) -> None:
        self._results = list(results)
        self.calls: list[list[dict[str, Any]]] = []

    async def complete_structured(
        self, messages: list[dict[str, Any]], schema: type[TriageExtraction]
    ) -> TriageExtraction:
        self.calls.append(messages)
        result = self._results.pop(0) if self._results else dict(FULL_EXTRACTION)
        if isinstance(result, Exception):
            raise result
        try:
            return schema.model_validate(result)
        except ValidationError as exc:
            # 与 pl_ai 一致：schema 校验失败一律转成坏数据异常
            raise BadDataError(str(exc)) from exc


FULL_EXTRACTION: dict[str, Any] = {
    "repairable": True,
    "affected_version": "2.1.0",
    "reproduce_condition": "连续点击三次重试后偶现失败",
    "expected_behavior": "重试成功后不再报错",
    "target_branch": "main",
}


async def _make_ticket(session: AsyncSession, *, version: int = 1) -> uuid.UUID:
    principal_id = uuid.uuid4()
    ticket_id = uuid.uuid4()
    await session.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试",
            groups=[],
            active=True,
        )
    )
    await session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="重试偶发失败",
            module="交易",
            status="分析中",
            owner_principal_id=principal_id,
            triage_state="pending",
            triage_gaps=[],
            current_round=0,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            version=version,
        )
    )
    return ticket_id


def _snapshot(ticket_id: uuid.UUID, version: int = 1) -> TicketSnapshot:
    return TicketSnapshot(
        ticket_no=f"FP-{ticket_id.hex[:8]}",
        title="重试偶发失败",
        description="用户点击重试三次后偶现失败",
        module="交易",
        version=version,
    )


# ---------------------------------------------------------------------------
# 验收标准 1：四要素缺任一项即判定信息不足
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("missing", list(TRIAGE_FIELDS))
async def test_missing_any_field_means_not_ready(db_session: AsyncSession, missing: str) -> None:
    payload = dict(FULL_EXTRACTION)
    payload[missing] = None
    model = StubModel(payload)
    ticket_id = await _make_ticket(db_session)

    service = TriageService(db_session, model)  # type: ignore[arg-type]
    outcome = await service.triage(ticket_id, _snapshot(ticket_id))

    assert outcome.conclusion.ready is False
    assert [gap.field for gap in outcome.conclusion.gaps] == [missing]


async def test_all_four_fields_present_means_ready(db_session: AsyncSession) -> None:
    model = StubModel(dict(FULL_EXTRACTION))
    ticket_id = await _make_ticket(db_session)

    service = TriageService(db_session, model)  # type: ignore[arg-type]
    outcome = await service.triage(ticket_id, _snapshot(ticket_id))

    assert outcome.conclusion.ready is True
    assert outcome.conclusion.gaps == ()
    assert outcome.conclusion.extracted["affected_version"] == "2.1.0"


# ---------------------------------------------------------------------------
# 验收标准 2：缺口清单每项含 field 与 reason
# ---------------------------------------------------------------------------
async def test_gaps_have_field_and_reason(db_session: AsyncSession) -> None:
    payload = dict(FULL_EXTRACTION)
    payload["target_branch"] = None
    model = StubModel(payload)
    ticket_id = await _make_ticket(db_session)

    service = TriageService(db_session, model)  # type: ignore[arg-type]
    outcome = await service.triage(ticket_id, _snapshot(ticket_id))

    gap = outcome.conclusion.gaps[0]
    assert gap.field == "target_branch"
    assert gap.reason == GAP_REASONS["target_branch"]
    assert gap.to_payload() == {
        "field": "target_branch",
        "reason": GAP_REASONS["target_branch"],
    }


# ---------------------------------------------------------------------------
# 验收标准 3：结论以 ticket.triaged 事件发出，payload 含 ready/extracted/gaps
# ---------------------------------------------------------------------------
async def test_conclusion_is_published_as_event(db_session: AsyncSession) -> None:
    model = StubModel(dict(FULL_EXTRACTION))
    ticket_id = await _make_ticket(db_session)

    service = TriageService(db_session, model)  # type: ignore[arg-type]
    await service.triage(ticket_id, _snapshot(ticket_id))

    row = (
        await db_session.execute(
            select(OutboxEvent.type, OutboxEvent.payload).where(
                OutboxEvent.aggregate_id == str(ticket_id)
            )
        )
    ).one()
    assert row.type == TRIAGED_EVENT
    payload = row.payload
    assert payload["ready"] is True
    assert set(payload["extracted"]) == set(TRIAGE_FIELDS)
    assert payload["gaps"] == []


# ---------------------------------------------------------------------------
# 验收标准 4：模型坏数据 → 系统原因，与信息不足区分
# ---------------------------------------------------------------------------
async def test_bad_data_is_system_reason_not_missing_info(
    db_session: AsyncSession,
) -> None:
    model = StubModel(BadDataError("模型输出不是合法 JSON"))
    ticket_id = await _make_ticket(db_session)

    service = TriageService(db_session, model)  # type: ignore[arg-type]
    outcome = await service.triage(ticket_id, _snapshot(ticket_id))

    conclusion = outcome.conclusion
    assert conclusion.ready is False
    assert conclusion.failure_kind == FAILURE_KIND_SYSTEM
    assert conclusion.failure_reason
    # 系统原因**不是**「信息不足」——不产出缺口清单
    assert conclusion.gaps == ()


async def test_system_reason_marks_triage_state_failed(
    db_session: AsyncSession,
) -> None:
    model = StubModel(BadDataError("坏数据"))
    ticket_id = await _make_ticket(db_session)

    service = TriageService(db_session, model)  # type: ignore[arg-type]
    await service.triage(ticket_id, _snapshot(ticket_id))

    row = (
        await db_session.execute(
            select(Ticket.triage_state, Ticket.triage_failure_kind).where(Ticket.id == ticket_id)
        )
    ).one()
    assert row.triage_state == "failed"
    assert row.triage_failure_kind == FAILURE_KIND_SYSTEM


# ---------------------------------------------------------------------------
# 验收标准 6：初筛不写 tickets.status
# ---------------------------------------------------------------------------
async def test_triage_never_writes_status(db_session: AsyncSession) -> None:
    model = StubModel(dict(FULL_EXTRACTION))
    ticket_id = await _make_ticket(db_session)

    service = TriageService(db_session, model)  # type: ignore[arg-type]
    await service.triage(ticket_id, _snapshot(ticket_id))

    row = (
        await db_session.execute(
            select(Ticket.status, Ticket.version).where(Ticket.id == ticket_id)
        )
    ).one()
    assert row.status == "分析中", "初筛不得写工单状态"
    assert row.version == 2, "初筛只推进 version，不动 status"


# ---------------------------------------------------------------------------
# 验收标准 7：输出不含负责人建议、不代写工单正文
# ---------------------------------------------------------------------------
async def test_output_cannot_contain_assignee(db_session: AsyncSession) -> None:
    """X6：模型多吐 assignee 字段会被 schema 拒绝（extra=forbid）。"""
    model = StubModel({**FULL_EXTRACTION, "assignee": "张三"})
    ticket_id = await _make_ticket(db_session)

    service = TriageService(db_session, model)  # type: ignore[arg-type]
    outcome = await service.triage(ticket_id, _snapshot(ticket_id))

    assert outcome.conclusion.failure_kind == FAILURE_KIND_SYSTEM
    assert "assignee" not in outcome.conclusion.extracted


def test_prompt_forbids_assignee_and_rewriting() -> None:
    """X6 / X12 写进提示词，也写进 schema。"""
    snapshot = TicketSnapshot(ticket_no="FP-1", title="标题", description="用户描述")
    messages = build_triage_messages(snapshot)
    system_prompt = messages[0]["content"]
    assert "不要给出负责人建议" in system_prompt
    assert "不要改写工单正文" in system_prompt
    assert "不要猜测" in system_prompt
    # 消息里带的是工单快照，不是任何改写
    assert messages[1]["content"].count("正文") == 1


# ---------------------------------------------------------------------------
# 验收标准 8：竞态 —— 后到者作废，先到者胜出（EDGE-24）
# ---------------------------------------------------------------------------
async def test_later_conclusion_is_superseded(db_session: AsyncSession) -> None:
    """同一工单被并发触发两次初筛：只有一次落库、只发一个事件。"""
    ticket_id = await _make_ticket(db_session)

    first = TriageService(db_session, StubModel(dict(FULL_EXTRACTION)))  # type: ignore[arg-type]
    second = TriageService(db_session, StubModel(dict(FULL_EXTRACTION)))  # type: ignore[arg-type]
    snapshot = _snapshot(ticket_id)

    outcome_first = await first.triage(ticket_id, snapshot)
    outcome_second = await second.triage(ticket_id, snapshot)

    assert outcome_first.superseded is False
    assert outcome_second.superseded is True, "后到者必须作废"

    events = (
        await db_session.execute(
            select(OutboxEvent.event_id).where(OutboxEvent.aggregate_id == str(ticket_id))
        )
    ).all()
    assert len(events) == 1, "不得产生两次结论"


async def test_concurrent_race_yields_single_conclusion(
    db_session: AsyncSession,
) -> None:
    import asyncio

    ticket_id = await _make_ticket(db_session)
    snapshot = _snapshot(ticket_id)
    service = TriageService(db_session, StubModel(dict(FULL_EXTRACTION)))  # type: ignore[arg-type]

    results = await asyncio.gather(
        service.triage(ticket_id, snapshot),
        service.triage(ticket_id, snapshot),
    )
    superseded = [r for r in results if r.superseded]
    assert len(superseded) == 1, "并发两次初筛必须恰好一次作废"

    events = (
        await db_session.execute(
            select(OutboxEvent.event_id).where(OutboxEvent.aggregate_id == str(ticket_id))
        )
    ).all()
    assert len(events) == 1


# ---------------------------------------------------------------------------
# 性能基线（PERF-02：初筛 P95 < 60s，模型抽取 P95 ≤ 40s）
# ---------------------------------------------------------------------------
@pytest.mark.perf
async def test_triage_overhead_within_budget(db_session: AsyncSession) -> None:
    """初筛自身的开销（不含模型耗时）必须远低于 60s 预算。

    模型时延取决于供应商，本地无法实测；这里量的是「除模型外的全部开销」。
    """
    ticket_id = await _make_ticket(db_session)
    service = TriageService(db_session, StubModel(dict(FULL_EXTRACTION)))  # type: ignore[arg-type]

    started = time.perf_counter()
    await service.triage(ticket_id, _snapshot(ticket_id))
    elapsed = time.perf_counter() - started

    assert elapsed < 5.0, f"初筛自身开销 {elapsed:.3f}s，超过预算"
