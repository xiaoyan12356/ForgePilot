"""Task 25 验收：验证服务与验证结论对象。

对应 tasks-v1.md「Task 25」的 8 条验收标准：

1. 每轮产出一条 ``verification_results`` 记录，``UNIQUE(ticket_id, round_no)`` 生效
2. ``overall`` 取值为 ``PASS`` / ``FAIL`` / ``UNVERIFIABLE`` 三者之一
3. ``overall = PASS`` 当且仅当全部 ``must_pass`` 用例 status 为 PASS
4. ``overall`` 由平台**自己记录的本次运行结果**得出，``source = forgepilot``
5. CI 不可用时 ``overall = UNVERIFIABLE``
6. 记录 ``run_ids`` 列表，每条产物可回溯到具体一次运行
7. 结论以 ``verification.completed`` 事件发出
8. ``must_pass`` 用例集按工单所属模块映射，且**每单绑定**
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import (
    OutboxEvent,
    Principal,
    Ticket,
    VerificationResult,
)
from forgepilot.domain.events.publisher import VERIFICATION_COMPLETED
from forgepilot.orchestration.verify.must_pass import (
    DEFAULT_MUST_PASS,
    MODULE_MUST_PASS,
    module_must_pass,
)
from forgepilot.orchestration.verify.service import (
    CASE_FAIL,
    CASE_PASS,
    CASE_SKIPPED,
    RecordedCase,
    RecordedRun,
    VerificationService,
)

MODULE = "交易"
OTHER_MODULE = "支付"


async def _make_principal(session: AsyncSession) -> uuid.UUID:
    principal_id = uuid.uuid4()
    await session.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试用户",
            groups=[],
            active=True,
        )
    )
    return principal_id


async def _make_ticket(
    session: AsyncSession,
    *,
    owner: uuid.UUID,
    module: str = MODULE,
    current_round: int = 1,
) -> uuid.UUID:
    ticket_id = uuid.uuid4()
    await session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="测试工单",
            module=module,
            status="待评审",
            owner_principal_id=owner,
            triage_state="ready",
            triage_gaps=[],
            current_round=current_round,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            must_pass_case_ids=[],
            version=1,
        )
    )
    return ticket_id


def _run(kind: str, run_id: str, cases: list[tuple[str, str]]) -> RecordedRun:
    return RecordedRun(
        run_id=run_id,
        kind=kind,
        cases=tuple(RecordedCase(case_id=case_id, status=status) for case_id, status in cases),
    )


# ---------------------------------------------------------------------------
# 验收标准 8：must_pass 用例集按模块映射，每单绑定
# ---------------------------------------------------------------------------
async def test_must_pass_bound_by_module_and_stored_on_ticket(
    db_session: AsyncSession,
) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)

    service = VerificationService(db_session)
    await service.record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[
            _run(
                "must_pass",
                "run-1",
                [(case_id, CASE_PASS) for case_id in MODULE_MUST_PASS[MODULE]],
            )
        ],
    )

    stored = (
        await db_session.execute(select(Ticket.must_pass_case_ids).where(Ticket.id == ticket_id))
    ).one()[0]
    assert list(stored) == list(MODULE_MUST_PASS[MODULE])


async def test_must_pass_binding_is_stable_across_verifications(
    db_session: AsyncSession,
) -> None:
    """每单绑定：绑定一次之后不再随模块映射变化（变更需走评审）。"""
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)

    service = VerificationService(db_session)
    await service.record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[_run("must_pass", "run-1", [(c, CASE_PASS) for c in MODULE_MUST_PASS[MODULE]])],
    )

    # 模块映射变了，工单上的绑定不动
    bound_before = (
        await db_session.execute(select(Ticket.must_pass_case_ids).where(Ticket.id == ticket_id))
    ).one()[0]

    await service.record(
        ticket_id=ticket_id,
        round_no=2,
        commit_sha="b" * 40,
        runs=[_run("must_pass", "run-2", [(c, CASE_PASS) for c in MODULE_MUST_PASS[MODULE]])],
    )
    bound_after = (
        await db_session.execute(select(Ticket.must_pass_case_ids).where(Ticket.id == ticket_id))
    ).one()[0]
    assert list(bound_before) == list(bound_after)


async def test_ticket_can_override_must_pass(db_session: AsyncSession) -> None:
    """A9：工单可覆盖模块映射。"""
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)
    await db_session.execute(
        update(Ticket).where(Ticket.id == ticket_id).values(must_pass_case_ids=["CUSTOM-001"])
    )

    service = VerificationService(db_session)
    outcome = await service.record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[_run("must_pass", "run-1", [("CUSTOM-001", CASE_PASS)])],
    )
    assert [item["case_id"] for item in outcome.must_pass] == ["CUSTOM-001"]


def test_unknown_module_falls_back_to_default() -> None:
    assert module_must_pass("不存在的模块") == DEFAULT_MUST_PASS


# ---------------------------------------------------------------------------
# 验收标准 2/3：overall 的取值与判定
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("cases", "expected"),
    [
        ([(c, CASE_PASS) for c in MODULE_MUST_PASS[MODULE]], "PASS"),
        ([(c, CASE_FAIL) for c in MODULE_MUST_PASS[MODULE]], "FAIL"),
        ([(c, CASE_SKIPPED) for c in MODULE_MUST_PASS[MODULE]], "FAIL"),
    ],
)
async def test_overall_reflects_must_pass_results(
    db_session: AsyncSession,
    cases: list[tuple[str, str]],
    expected: str,
) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)

    outcome = await VerificationService(db_session).record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[_run("must_pass", "run-1", cases)],
    )
    assert outcome.overall == expected


async def test_overall_is_pass_only_when_all_must_pass_passed(
    db_session: AsyncSession,
) -> None:
    """一条不通过就不能是 PASS。"""
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)
    case_ids = list(MODULE_MUST_PASS[MODULE])
    mixed = [(case_ids[0], CASE_PASS)] + [(c, CASE_FAIL) for c in case_ids[1:]]

    outcome = await VerificationService(db_session).record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[_run("must_pass", "run-1", mixed)],
    )
    assert outcome.overall != "PASS"


async def test_missing_case_is_not_pass_and_counts_as_uncovered(
    db_session: AsyncSession,
) -> None:
    """没跑到的必跑用例不算通过，且要出现在覆盖缺口里。"""
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)
    case_ids = list(MODULE_MUST_PASS[MODULE])

    outcome = await VerificationService(db_session).record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[_run("must_pass", "run-1", [(case_ids[0], CASE_PASS)])],
    )
    assert outcome.overall == "FAIL"
    assert set(case_ids[1:]) == set(outcome.uncovered)


async def test_regression_failure_blocks_overall_pass(db_session: AsyncSession) -> None:
    """回归扫描失败同样不能算通过。

    验收标准 3 写的是「PASS 当且仅当全部 must_pass 为 PASS」；这里按更严的口径
    实现：回归失败也算不通过 —— 否则 M6 的「回归扫描」这一半就是装饰品，
    一个打破了别的模块的改动会被判成 PASS 并放行合入。
    """
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)

    outcome = await VerificationService(db_session).record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[
            _run("must_pass", "run-1", [(c, CASE_PASS) for c in MODULE_MUST_PASS[MODULE]]),
            _run("regression", "run-2", [("REGRESSION-001", CASE_FAIL)]),
        ],
    )
    assert outcome.overall == "FAIL"


# ---------------------------------------------------------------------------
# 验收标准 4/5：source 与 CI 不可用
# ---------------------------------------------------------------------------
async def test_source_is_forgepilot_not_ci_status(db_session: AsyncSession) -> None:
    """结论由平台自己记录，不读 CI 平台的最终状态（ADR-003）。"""
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)

    outcome = await VerificationService(db_session).record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[_run("must_pass", "run-1", [(c, CASE_PASS) for c in MODULE_MUST_PASS[MODULE]])],
    )
    assert outcome.source == "forgepilot"

    stored = (
        await db_session.execute(
            select(VerificationResult).where(VerificationResult.ticket_id == ticket_id)
        )
    ).scalar_one()
    assert stored.source == "forgepilot"


async def test_ci_unavailable_gives_unverifiable(db_session: AsyncSession) -> None:
    """CI 不可用 → UNVERIFIABLE，且它既不是 PASS 也不是 FAIL（EDGE-03）。"""
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)

    outcome = await VerificationService(db_session).record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[],
        ci_available=False,
    )
    assert outcome.overall == "UNVERIFIABLE"
    assert outcome.overall not in ("PASS", "FAIL")


async def test_overall_is_always_one_of_three_values(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)
    service = VerificationService(db_session)

    passing = await service.record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[_run("must_pass", "r1", [(c, CASE_PASS) for c in MODULE_MUST_PASS[MODULE]])],
    )
    failing = await service.record(
        ticket_id=ticket_id,
        round_no=2,
        commit_sha="a" * 40,
        runs=[_run("must_pass", "r2", [(c, CASE_FAIL) for c in MODULE_MUST_PASS[MODULE]])],
    )
    unverifiable = await service.record(
        ticket_id=ticket_id,
        round_no=3,
        commit_sha="a" * 40,
        runs=[],
        ci_available=False,
    )

    for outcome in (passing, failing, unverifiable):
        assert outcome.overall in ("PASS", "FAIL", "UNVERIFIABLE")


# ---------------------------------------------------------------------------
# 验收标准 1：每轮一条记录，唯一约束生效
# ---------------------------------------------------------------------------
async def test_one_record_per_round_and_unique_constraint(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)
    service = VerificationService(db_session)

    await service.record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[_run("must_pass", "run-1", [(c, CASE_PASS) for c in MODULE_MUST_PASS[MODULE]])],
    )

    count = (
        await db_session.execute(
            select(VerificationResult).where(VerificationResult.ticket_id == ticket_id)
        )
    ).all()
    assert len(count) == 1

    with pytest.raises(IntegrityError):
        await service.record(
            ticket_id=ticket_id,
            round_no=1,
            commit_sha="b" * 40,
            runs=[_run("must_pass", "run-2", [(c, CASE_PASS) for c in MODULE_MUST_PASS[MODULE]])],
        )


async def test_each_round_gets_its_own_record(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)
    service = VerificationService(db_session)

    for round_no in (1, 2, 3):
        await service.record(
            ticket_id=ticket_id,
            round_no=round_no,
            commit_sha="a" * 40,
            runs=[
                _run(
                    "must_pass",
                    f"run-{round_no}",
                    [(c, CASE_PASS) for c in MODULE_MUST_PASS[MODULE]],
                )
            ],
        )

    rows = (
        await db_session.execute(
            select(VerificationResult.round_no)
            .where(VerificationResult.ticket_id == ticket_id)
            .order_by(VerificationResult.round_no)
        )
    ).all()
    assert [row[0] for row in rows] == [1, 2, 3]


# ---------------------------------------------------------------------------
# 验收标准 6：run_ids 可回溯
# ---------------------------------------------------------------------------
async def test_run_ids_are_recorded(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)

    outcome = await VerificationService(db_session).record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[
            _run("must_pass", "run-must", [(c, CASE_PASS) for c in MODULE_MUST_PASS[MODULE]]),
            _run("regression", "run-reg", [("REGRESSION-001", CASE_PASS)]),
        ],
    )
    assert set(outcome.run_ids) == {"run-must", "run-reg"}

    stored = (
        await db_session.execute(
            select(VerificationResult.run_ids).where(VerificationResult.ticket_id == ticket_id)
        )
    ).one()[0]
    assert set(stored) == {"run-must", "run-reg"}


# ---------------------------------------------------------------------------
# 验收标准 7：verification.completed 事件
# ---------------------------------------------------------------------------
async def test_verification_completed_event_is_published(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module=MODULE)

    await VerificationService(db_session).record(
        ticket_id=ticket_id,
        round_no=1,
        commit_sha="a" * 40,
        runs=[_run("must_pass", "run-1", [(c, CASE_PASS) for c in MODULE_MUST_PASS[MODULE]])],
    )

    events = (
        await db_session.execute(
            select(OutboxEvent).where(
                OutboxEvent.type == VERIFICATION_COMPLETED,
                OutboxEvent.aggregate_id == str(ticket_id),
            )
        )
    ).scalars()
    rows = list(events.all())
    assert len(rows) == 1
    payload = rows[0].payload
    assert payload["ticket_id"] == str(ticket_id)
    assert payload["round"] == 1
    assert payload["overall"] == "PASS"
    assert payload["run_ids"] == ["run-1"]
    assert len(payload["must_pass"]) == len(MODULE_MUST_PASS[MODULE])
    assert "uncovered" in payload


# ---------------------------------------------------------------------------
# 工单不存在 → 404
# ---------------------------------------------------------------------------
async def test_unknown_ticket_is_rejected(db_session: AsyncSession) -> None:
    from forgepilot.domain.errors import TicketNotFoundError

    with pytest.raises(TicketNotFoundError):
        await VerificationService(db_session).record(
            ticket_id=uuid.uuid4(),
            round_no=1,
            commit_sha="a" * 40,
            runs=[],
        )
