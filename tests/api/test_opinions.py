"""Task 8 验收：意见提交、锚点固化与「不阻塞」语义。"""

from __future__ import annotations

import time
import uuid

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Principal, Task, Ticket
from forgepilot.domain.review.opinions import (
    ANCHOR_CODE_LINE,
    ANCHOR_NONE,
    ANCHOR_SCREENSHOT,
    ANCHOR_TEST_REPORT,
    STATUS_DRAFT,
    STATUS_PENDING_NEXT_ROUND,
    InvalidAnchorError,
    OpinionDraft,
    build_code_line_anchor,
    build_screenshot_anchor,
    build_test_report_anchor,
    list_opinions,
    pending_opinions,
    submit_opinion,
    validate_anchor,
)


async def _make_ticket(
    session: AsyncSession, *, principal_id: uuid.UUID | None = None
) -> tuple[uuid.UUID, uuid.UUID]:
    if principal_id is None:
        principal_id = uuid.uuid4()
        await session.execute(
            insert(Principal).values(
                id=principal_id,
                external_id=f"ext-{principal_id}",
                name="测试",
                groups=[],
                active=True,
            )
        )
    ticket_id = uuid.uuid4()
    await session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="测试工单",
            module="模块",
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
    return ticket_id, principal_id


# ---------------------------------------------------------------------------
# 验收标准 1/2：四种锚点类型；代码行锚点固化原文与函数签名
# ---------------------------------------------------------------------------
def test_four_anchor_types_are_supported() -> None:
    code_line = build_code_line_anchor(
        repo="forge/payments",
        file_path="src/network/retry.ts",
        line_no=47,
        line_text="if (retry.count < MAX_RETRIES) {",
        function_signature="function scheduleRetry(request) {",
        base_commit="a83c51e",
    )
    screenshot = build_screenshot_anchor(
        object_key="prod/FP-1042/round-1/abc.png", sha256="abc", run_id="run-1"
    )
    report = build_test_report_anchor(
        run_id="run-1",
        case_id="UT-RETRY-LIMIT",
        report_object_key="prod/FP-1042/round-1/abc.xml",
    )

    for anchor_type, anchor in (
        (ANCHOR_CODE_LINE, code_line),
        (ANCHOR_SCREENSHOT, screenshot),
        (ANCHOR_TEST_REPORT, report),
        (ANCHOR_NONE, None),
    ):
        validated = validate_anchor(anchor_type, anchor)
        assert validated["type"] == anchor_type

    # 代码行锚点必须同时固化行原文与函数签名（行号会漂移）
    assert code_line["line_text"] == "if (retry.count < MAX_RETRIES) {"
    assert code_line["function_signature"] == "function scheduleRetry(request) {"


def test_invalid_anchor_is_rejected() -> None:
    with pytest.raises(InvalidAnchorError):
        validate_anchor(ANCHOR_CODE_LINE, {"file_path": "a.ts", "line_no": 1})
    with pytest.raises(InvalidAnchorError):
        validate_anchor("unknown_type", {})
    with pytest.raises(InvalidAnchorError):
        validate_anchor(ANCHOR_SCREENSHOT, {"object_key": "k", "sha256": "s"})


# ---------------------------------------------------------------------------
# 验收标准 3：初始状态为 PENDING_NEXT_ROUND 或 DRAFT
# ---------------------------------------------------------------------------
async def test_opinion_initial_status(db_session: AsyncSession) -> None:
    ticket_id, principal_id = await _make_ticket(db_session)

    submitted = await submit_opinion(
        db_session,
        OpinionDraft(
            ticket_id=ticket_id,
            author_principal_id=principal_id,
            body="这里要加个重试上限",
            anchor_type=ANCHOR_NONE,
        ),
    )
    draft = await submit_opinion(
        db_session,
        OpinionDraft(
            ticket_id=ticket_id,
            author_principal_id=principal_id,
            body="草稿：再想想",
            anchor_type=ANCHOR_NONE,
            as_draft=True,
        ),
    )
    assert submitted.status == STATUS_PENDING_NEXT_ROUND
    assert draft.status == STATUS_DRAFT


# ---------------------------------------------------------------------------
# 验收标准 4：提交意见不改变任务/工单状态，也不新建工单
# ---------------------------------------------------------------------------
async def test_opinion_does_not_change_state_or_create_ticket(
    db_session: AsyncSession,
) -> None:
    ticket_id, principal_id = await _make_ticket(db_session)
    task_id = uuid.uuid4()
    await db_session.execute(
        insert(Task).values(
            id=task_id,
            ticket_id=ticket_id,
            round_no=1,
            status="执行中",
            priority=0,
            attempt=0,
        )
    )

    tickets_before = (
        await db_session.execute(select(func.count()).select_from(Ticket))
    ).scalar_one()
    await submit_opinion(
        db_session,
        OpinionDraft(
            ticket_id=ticket_id,
            author_principal_id=principal_id,
            body="请补充边界条件",
            anchor_type=ANCHOR_NONE,
        ),
    )

    ticket = (
        await db_session.execute(
            select(Ticket.status, Ticket.version, Ticket.current_round).where(
                Ticket.id == ticket_id
            )
        )
    ).one()
    task = (await db_session.execute(select(Task.status).where(Task.id == task_id))).one()
    tickets_after = (
        await db_session.execute(select(func.count()).select_from(Ticket))
    ).scalar_one()

    assert ticket.status == "待评审", "提交意见不得改变工单状态"
    assert ticket.version == 1, "提交意见不得推进工单版本"
    assert task.status == "执行中", "提交意见不得改变任务状态"
    assert tickets_after == tickets_before, "提交意见不得新建工单"


# ---------------------------------------------------------------------------
# 验收标准 5/6：可查、状态不会自动变 ADDRESSED
# ---------------------------------------------------------------------------
async def test_opinion_is_readable_within_2s(db_session: AsyncSession) -> None:
    ticket_id, principal_id = await _make_ticket(db_session)
    started = time.perf_counter()
    await submit_opinion(
        db_session,
        OpinionDraft(
            ticket_id=ticket_id,
            author_principal_id=principal_id,
            body="这条要在 2 秒内可查",
            anchor_type=ANCHOR_NONE,
        ),
    )
    opinions = await list_opinions(db_session, ticket_id=ticket_id)
    elapsed = time.perf_counter() - started

    assert len(opinions) == 1
    assert elapsed < 2.0, f"意见提交后查询耗时 {elapsed:.3f}s，超过 2s"


async def test_opinion_status_never_auto_becomes_addressed(
    db_session: AsyncSession,
) -> None:
    """EDGE-14：意见状态绝不自动变为「已处理」。"""
    ticket_id, principal_id = await _make_ticket(db_session)
    await submit_opinion(
        db_session,
        OpinionDraft(
            ticket_id=ticket_id,
            author_principal_id=principal_id,
            body="Agent 根本没改",
            anchor_type=ANCHOR_NONE,
        ),
    )
    opinions = await list_opinions(db_session, ticket_id=ticket_id)
    assert opinions[0].status == STATUS_PENDING_NEXT_ROUND
    assert opinions[0].addressed_by_heuristic is False


async def test_pending_opinions_are_next_round_work(
    db_session: AsyncSession,
) -> None:
    """待处理意见是下一轮的输入（INV-4）。"""
    ticket_id, principal_id = await _make_ticket(db_session)
    await submit_opinion(
        db_session,
        OpinionDraft(
            ticket_id=ticket_id,
            author_principal_id=principal_id,
            body="待处理",
            anchor_type=ANCHOR_NONE,
        ),
    )
    await submit_opinion(
        db_session,
        OpinionDraft(
            ticket_id=ticket_id,
            author_principal_id=principal_id,
            body="草稿不算",
            anchor_type=ANCHOR_NONE,
            as_draft=True,
        ),
    )
    pending = await pending_opinions(db_session, ticket_id=ticket_id)
    assert len(pending) == 1
    assert pending[0].body == "待处理"


async def test_empty_body_is_rejected(db_session: AsyncSession) -> None:
    ticket_id, principal_id = await _make_ticket(db_session)
    with pytest.raises(ValueError, match="正文"):
        await submit_opinion(
            db_session,
            OpinionDraft(
                ticket_id=ticket_id,
                author_principal_id=principal_id,
                body="   ",
                anchor_type=ANCHOR_NONE,
            ),
        )


async def test_opinion_row_is_persisted(db_session: AsyncSession) -> None:
    ticket_id, principal_id = await _make_ticket(db_session)
    await submit_opinion(
        db_session,
        OpinionDraft(
            ticket_id=ticket_id,
            author_principal_id=principal_id,
            body="锚点也要固化",
            anchor_type=ANCHOR_CODE_LINE,
            anchor=build_code_line_anchor(
                repo="forge/payments",
                file_path="src/a.ts",
                line_no=3,
                line_text="const x = 1;",
                function_signature="function f() {",
                base_commit="abc123",
            ),
        ),
    )
    opinions = await list_opinions(db_session, ticket_id=ticket_id)
    record = opinions[0]
    assert record.anchor_type == ANCHOR_CODE_LINE
    anchor = record.anchor
    assert anchor is not None
    assert anchor["line_text"] == "const x = 1;"
    assert anchor["function_signature"] == "function f() {"
    assert record.addressed_round is None
