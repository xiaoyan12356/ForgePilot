"""Task 36 验收：TAPD 状态对账作业。

对应 tasks-v1.md「Task 36」的 6 条验收标准：

1. 对账按 §2.3.7 映射表折算后，一致率 ≥ 99%
2. 冲突项（TAPD 关闭但本地待评审）**100% 产生告警**，且不计入一致率分母
3. 对账为每日定时作业，同时支持手动触发
4. 对账结果出具日报：一致率、冲突数、冲突明细
5. 回写只写白名单内的 4 个状态值
6. 对账结果与每日对账任务状态可经接口查询
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import (
    RECONCILE_STATUS_DEGRADED,
    RECONCILE_STATUS_SUCCEEDED,
    RECONCILE_TRIGGER_MANUAL,
    RECONCILE_TRIGGER_SCHEDULED,
    Principal,
    ReconcileConflict,
    ReconcileRun,
    Ticket,
)
from forgepilot.adapters.errors import DependencyUnavailableError
from forgepilot.adapters.tapd import LOCAL_TO_TAPD_WHITELIST
from forgepilot.domain.tickets.reconcile import (
    CONFLICT_CLOSED_IN_REVIEW,
    ReconcileRepository,
    classify_ticket,
    summarize,
)
from forgepilot.workers.reconcile import ReconcileWorker

WORKSPACE_ID = "ws-1"
RUN_DATE = date(2026, 12, 12)


class StubTapd:
    """假 TAPD 适配器。"""

    def __init__(
        self,
        issues: list[dict[str, Any]] | None = None,
        error: Exception | None = None,
    ) -> None:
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
    ticket_no: str,
    status: str,
    tapd_status_raw: str | None,
    owner_id: uuid.UUID,
) -> uuid.UUID:
    ticket_id = uuid.uuid4()
    await session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=ticket_no,
            title=f"工单 {ticket_no}",
            module="交易",
            status=status,
            tapd_status_raw=tapd_status_raw,
            owner_principal_id=owner_id,
            triage_state="pending",
            triage_gaps=[],
            current_round=0,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            version=1,
        )
    )
    return ticket_id


def _issue(ticket_no: str, status: str) -> dict[str, Any]:
    return {
        "id": ticket_no,
        "ticket_no": ticket_no,
        "title": f"工单 {ticket_no}",
        "module": "交易",
        "status": status,
        "owner": "emp-1",
        "workspace_id": WORKSPACE_ID,
    }


def _worker(
    session: AsyncSession,
    stub: StubTapd,
    *,
    alert: Any = None,
) -> ReconcileWorker:
    """造一个对账作业。

    ``run_once(session=...)`` 由调用方持有事务，因此这里给的 session factory
    只是占位；只有 ``run_forever``（自己开事务）才真的用它。
    """
    factory = async_sessionmaker(bind=session.bind)
    return ReconcileWorker(
        factory,
        stub,  # type: ignore[arg-type]
        workspace_id=WORKSPACE_ID,
        alert=alert,
        today=lambda: RUN_DATE,
    )


# ---------------------------------------------------------------------------
# 验收标准 1：按 §2.3.7 映射表折算后，一致率 ≥ 99%
# ---------------------------------------------------------------------------
async def test_consistency_rate_meets_threshold(db_session: AsyncSession) -> None:
    """100 张单里 99 张一致 → 一致率 99%，刚好达到 AC-10 的门槛。"""
    owner_id = await _make_principal(db_session)
    issues: list[dict[str, Any]] = []
    for index in range(99):
        ticket_no = f"FP-OK-{index:03d}"
        await _make_ticket(
            db_session,
            ticket_no=ticket_no,
            status="分析中",
            tapd_status_raw="新建",
            owner_id=owner_id,
        )
        issues.append(_issue(ticket_no, "新建"))

    # 第 100 张：TAPD 折算为「待评审」，本地却还停在「分析中」——
    # 本地**落后于** TAPD（本地没跟上），因此是不一致
    await _make_ticket(
        db_session,
        ticket_no="FP-BAD-000",
        status="分析中",
        tapd_status_raw="已解决",
        owner_id=owner_id,
    )
    issues.append(_issue("FP-BAD-000", "已解决"))

    worker = _worker(db_session, StubTapd(issues))
    report = await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)

    assert report.total == 100, "分母是参与比对的工单数"
    assert report.consistent == 99
    assert report.consistency_rate == 0.99
    assert report.meets_threshold is True, "一致率 99% 应达到门槛"


async def test_rate_below_threshold_is_reported(db_session: AsyncSession) -> None:
    """一般不一致**计入分母** —— 否则一致率永远接近 100%，99% 的门槛失去意义。

    2 张不一致 → 一致率 90% → 达不到门槛。
    """
    owner_id = await _make_principal(db_session)
    issues: list[dict[str, Any]] = []
    for index in range(10):
        ticket_no = f"FP-MIX-{index:03d}"
        # 一半相符（TAPD 新建 → 本地分析中），一半本地落后于 TAPD
        # （TAPD 已解决 → 折算为待评审，本地还在分析中）
        status = "分析中"
        tapd_status = "新建" if index < 5 else "已解决"
        await _make_ticket(
            db_session,
            ticket_no=ticket_no,
            status=status,
            tapd_status_raw=tapd_status,
            owner_id=owner_id,
        )
        issues.append(_issue(ticket_no, tapd_status))

    worker = _worker(db_session, StubTapd(issues))
    report = await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)

    assert report.total == 10, "一般不一致计入分母"
    assert report.consistent == 5
    assert report.consistency_rate == 0.5
    assert report.meets_threshold is False


async def test_never_synced_tickets_are_out_of_scope(db_session: AsyncSession) -> None:
    """``tapd_status_raw`` 为空的工单不参与对账 —— 它从没进过 TAPD。

    这类单是本地新建、还没同步到 TAPD 的，拿它跟 TAPD 比没有意义。
    """
    owner_id = await _make_principal(db_session)
    await _make_ticket(
        db_session,
        ticket_no="FP-NEVER-SYNCED",
        status="分析中",
        tapd_status_raw=None,
        owner_id=owner_id,
    )
    worker = _worker(db_session, StubTapd([]))
    report = await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)

    assert report.total == 0, "未同步过的工单不进对账样本"
    assert report.conflict_count == 0


async def test_local_ahead_is_not_counted_as_inconsistent(db_session: AsyncSession) -> None:
    """本地领先（TAPD 没跟上本地）不算不一致 —— 否则一致率恒为 0。"""
    owner_id = await _make_principal(db_session)
    await _make_ticket(
        db_session,
        ticket_no="FP-AHEAD-1",
        status="修复中",
        tapd_status_raw="已指派",
        owner_id=owner_id,
    )
    worker = _worker(db_session, StubTapd([_issue("FP-AHEAD-1", "已指派")]))
    report = await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)

    assert report.total == 1
    assert report.consistent == 1
    assert report.consistency_rate == 1.0
    assert report.conflict_count == 0


def test_mapping_table_is_the_only_source_of_truth() -> None:
    """折算口径必须直接复用 §2.3.7 的映射表，不能各写一套。"""
    from forgepilot.adapters.tapd import map_tapd_status

    verdict = classify_ticket(_pair("FP-1", "分析中", "新建"))
    mapped = map_tapd_status("新建")
    assert verdict.mapped_status == mapped.local_status
    assert verdict.consistent is (mapped.local_status == "分析中")


def _pair(ticket_no: str, local_status: str, tapd_status: str) -> Any:
    from forgepilot.domain.tickets.reconcile import TicketStatusPair

    return TicketStatusPair(ticket_no=ticket_no, local_status=local_status, tapd_status=tapd_status)


# ---------------------------------------------------------------------------
# 验收标准 2：冲突项 100% 产生告警，且不计入一致率分母
# ---------------------------------------------------------------------------
async def test_conflicts_are_alerted_and_excluded_from_denominator(
    db_session: AsyncSession,
) -> None:
    """TAPD 已关闭而本地在待评审 → 每条冲突都告警，且不进一致率分母。"""
    owner_id = await _make_principal(db_session)
    issues: list[dict[str, Any]] = []
    for index in range(3):
        ticket_no = f"FP-CONFLICT-{index}"
        await _make_ticket(
            db_session,
            ticket_no=ticket_no,
            status="待评审",
            tapd_status_raw="已关闭",
            owner_id=owner_id,
        )
        issues.append(_issue(ticket_no, "已关闭"))

    # 另加 97 张一致的单，用来验证冲突项确实没进分母
    for index in range(97):
        ticket_no = f"FP-OK2-{index:03d}"
        await _make_ticket(
            db_session,
            ticket_no=ticket_no,
            status="分析中",
            tapd_status_raw="新建",
            owner_id=owner_id,
        )
        issues.append(_issue(ticket_no, "新建"))

    alerts: list[Any] = []
    worker = _worker(db_session, StubTapd(issues), alert=lambda c, r: alerts.append((c, r)))
    report = await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)

    # 100% 告警：3 条冲突 → 3 条告警，一条不落
    assert report.conflict_count == 3
    assert len(alerts) == 3, "冲突项必须 100% 产生告警"
    assert {conflict.ticket_no for conflict, _ in alerts} == {
        "FP-CONFLICT-0",
        "FP-CONFLICT-1",
        "FP-CONFLICT-2",
    }
    assert all(conflict.kind == CONFLICT_CLOSED_IN_REVIEW for conflict, _ in alerts)

    # 不计入一致率分母：库里 100 张单，3 张冲突被排除 → 分母是 97
    assert report.total == 97, "冲突项不计入一致率分母"
    assert report.consistent == 97
    assert report.consistency_rate == 1.0

    # 库里留有「已告警」的可核对凭据
    repository = ReconcileRepository(db_session)
    run = await repository.get_run_by_date(RUN_DATE)
    assert run is not None
    records = await repository.list_conflicts(run.id)
    assert len(records) == 3
    assert all(record.alerted for record in records), "每条冲突都必须标记为已告警"


async def test_unknown_tapd_status_is_a_conflict_and_alerted(db_session: AsyncSession) -> None:
    """未收录的 TAPD 状态落入冲突分支并告警 —— 未知状态不能猜。"""
    owner_id = await _make_principal(db_session)
    await _make_ticket(
        db_session,
        ticket_no="FP-UNKNOWN-1",
        status="分析中",
        tapd_status_raw="某个没收录的状态",
        owner_id=owner_id,
    )
    alerts: list[Any] = []
    worker = _worker(
        db_session,
        StubTapd([_issue("FP-UNKNOWN-1", "某个没收录的状态")]),
        alert=lambda c, r: alerts.append((c, r)),
    )
    report = await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)

    assert report.conflict_count == 1
    assert len(alerts) == 1
    assert report.total == 0, "冲突项不计入一致率分母"


# ---------------------------------------------------------------------------
# 验收标准 3：每日定时作业 + 手动触发
# ---------------------------------------------------------------------------
async def test_scheduled_and_manual_triggers_both_work(db_session: AsyncSession) -> None:
    """定时触发与手动触发走同一条代码路径，结果口径一致。"""
    owner_id = await _make_principal(db_session)
    await _make_ticket(
        db_session,
        ticket_no="FP-TRIG-1",
        status="分析中",
        tapd_status_raw="新建",
        owner_id=owner_id,
    )
    stub = StubTapd([_issue("FP-TRIG-1", "新建")])
    worker = _worker(db_session, stub)

    scheduled = await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)
    manual = await worker.run_once(trigger=RECONCILE_TRIGGER_MANUAL, session=db_session)

    assert scheduled.trigger == RECONCILE_TRIGGER_SCHEDULED
    assert manual.trigger == RECONCILE_TRIGGER_MANUAL
    assert scheduled.total == manual.total
    assert scheduled.consistency_rate == manual.consistency_rate
    assert stub.fetch_calls, "两次都真的拉了 TAPD"


async def test_scheduled_loop_runs_daily(db_engine: AsyncEngine) -> None:
    """每日定时作业的常驻循环：跑满 ``max_iterations`` 次后退出。

    用 ``db_engine`` 而不是 ``db_session`` —— 常驻循环自己开事务，
    需要一个真正能开新会话的 session factory。``db_engine`` 夹具**不回滚**，
    因此本用例自己清理写入的数据，不污染其它用例。
    """
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        owner_id = await _make_principal(session)
        ticket_id = await _make_ticket(
            session,
            ticket_no="FP-LOOP-1",
            status="分析中",
            tapd_status_raw="新建",
            owner_id=owner_id,
        )

    stub = StubTapd([_issue("FP-LOOP-1", "新建")])
    worker = ReconcileWorker(
        factory,
        stub,  # type: ignore[arg-type]
        workspace_id=WORKSPACE_ID,
        today=lambda: RUN_DATE,
    )

    await worker.run_forever(interval_seconds=0.0, max_iterations=2)

    assert len(stub.fetch_calls) == 2, "定时循环每次都应跑一轮对账"

    async with factory() as session, session.begin():
        rows = (
            await session.execute(
                select(ReconcileRun.id, ReconcileRun.trigger).where(
                    ReconcileRun.run_date == RUN_DATE
                )
            )
        ).all()
    assert len(rows) == 1, "同一天只留一份对账结果"
    assert rows[0].trigger == RECONCILE_TRIGGER_SCHEDULED

    # 清理：db_engine 夹具不回滚，写进来的数据必须自己删掉
    async with factory() as session, session.begin():
        await session.execute(delete(Ticket).where(Ticket.id == ticket_id))
        await session.execute(delete(Principal).where(Principal.id == owner_id))
        await session.execute(delete(ReconcileRun).where(ReconcileRun.run_date == RUN_DATE))


async def test_degraded_when_tapd_unavailable(db_session: AsyncSession) -> None:
    """TAPD 不可用 → 作业降级，不产出假的对账结果。"""
    stub = StubTapd(error=DependencyUnavailableError("TAPD 挂了"))
    worker = _worker(db_session, stub)

    report = await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)

    assert report.status == RECONCILE_STATUS_DEGRADED
    assert report.ok is False
    assert report.consistency_rate is None, "没有 TAPD 侧状态就没有一致率可言"
    assert "TAPD 不可用" in str(report.detail)


# ---------------------------------------------------------------------------
# 验收标准 4：日报（一致率、冲突数、冲突明细）
# ---------------------------------------------------------------------------
async def test_daily_report_contains_rate_and_conflict_details(db_session: AsyncSession) -> None:
    """日报给出三要素：一致率、冲突数、冲突明细。"""
    owner_id = await _make_principal(db_session)
    await _make_ticket(
        db_session,
        ticket_no="FP-REPORT-1",
        status="待评审",
        tapd_status_raw="已关闭",
        owner_id=owner_id,
    )
    await _make_ticket(
        db_session,
        ticket_no="FP-REPORT-2",
        status="分析中",
        tapd_status_raw="新建",
        owner_id=owner_id,
    )
    worker = _worker(
        db_session, StubTapd([_issue("FP-REPORT-1", "已关闭"), _issue("FP-REPORT-2", "新建")])
    )
    report = await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)

    payload = report.to_payload()
    assert payload["consistency_rate"] == 1.0
    assert payload["conflicts"] == 1
    assert len(payload["conflict_details"]) == 1
    detail = payload["conflict_details"][0]
    assert detail["ticket_no"] == "FP-REPORT-1"
    assert detail["local_status"] == "待评审"
    assert detail["tapd_status"] == "已关闭"
    assert detail["kind"] == CONFLICT_CLOSED_IN_REVIEW
    assert detail["reason"]

    # 日报也落在库里，接口层可以直接取
    repository = ReconcileRepository(db_session)
    run = await repository.get_run_by_date(RUN_DATE)
    assert run is not None
    assert run.to_payload()["conflicts"] == 1
    assert run.to_payload()["consistency_rate"] == 1.0


# ---------------------------------------------------------------------------
# 验收标准 5：回写只写白名单内的 4 个状态值
# ---------------------------------------------------------------------------
async def test_write_back_only_whitelisted_statuses(db_session: AsyncSession) -> None:
    """只有白名单里的 4 个本地状态会被回写到 TAPD。"""
    owner_id = await _make_principal(db_session)
    cases: list[tuple[str, str]] = [
        ("FP-WB-READY", "待修复·已就绪"),
        ("FP-WB-FIXING", "修复中"),
        ("FP-WB-REVIEW", "待评审"),
        ("FP-WB-DONE", "已完成"),
        ("FP-WB-ANALYZING", "分析中"),
        ("FP-WB-NEEDINFO", "待修复·待补充"),
        ("FP-WB-FAILED", "失败"),
    ]
    issues: list[dict[str, Any]] = []
    for ticket_no, status in cases:
        await _make_ticket(
            db_session,
            ticket_no=ticket_no,
            status=status,
            tapd_status_raw="新建",
            owner_id=owner_id,
        )
        # TAPD 侧给一个与本地「相符」的状态，回写才有意义
        issues.append(_issue(ticket_no, "新建"))

    stub = StubTapd(issues)
    worker = _worker(db_session, stub)
    await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)

    written = {call["issue_id"]: call["status"] for call in stub.write_back_calls}
    assert set(written) == {
        "FP-WB-READY",
        "FP-WB-FIXING",
        "FP-WB-REVIEW",
        "FP-WB-DONE",
    }, "非白名单状态一律不回写"
    assert set(written.values()) <= {"已指派", "处理中", "待验证", "已关闭"}
    assert len(LOCAL_TO_TAPD_WHITELIST) == 4


async def test_conflicting_ticket_is_never_written_back(db_session: AsyncSession) -> None:
    """冲突项不回写 —— 对账的价值是把冲突暴露给人，不是替人做决定。"""
    owner_id = await _make_principal(db_session)
    await _make_ticket(
        db_session,
        ticket_no="FP-WB-CONFLICT",
        status="待评审",
        tapd_status_raw="已关闭",
        owner_id=owner_id,
    )
    stub = StubTapd([_issue("FP-WB-CONFLICT", "已关闭")])
    worker = _worker(db_session, stub)
    await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)

    assert stub.write_back_calls == [], "冲突项不得回写"


# ---------------------------------------------------------------------------
# 验收标准 6：对账结果与每日对账任务状态可经接口查询
# ---------------------------------------------------------------------------
async def test_reconcile_result_and_task_status_are_queryable(db_session: AsyncSession) -> None:
    """接口层要能查到：最近一次对账结果 + 每日对账任务状态 + 冲突明细。"""
    owner_id = await _make_principal(db_session)
    await _make_ticket(
        db_session,
        ticket_no="FP-QUERY-1",
        status="待评审",
        tapd_status_raw="已关闭",
        owner_id=owner_id,
    )
    worker = _worker(db_session, StubTapd([_issue("FP-QUERY-1", "已关闭")]))
    await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)

    repository = ReconcileRepository(db_session)

    latest = await repository.get_latest_run()
    assert latest is not None
    assert latest.status == RECONCILE_STATUS_SUCCEEDED
    assert latest.trigger == RECONCILE_TRIGGER_SCHEDULED
    assert latest.run_date == RUN_DATE
    assert latest.conflicts == 1

    by_date = await repository.get_run_by_date(RUN_DATE)
    assert by_date is not None
    assert by_date.id == latest.id

    conflicts = await repository.list_conflicts(latest.id)
    assert [c.ticket_no for c in conflicts] == ["FP-QUERY-1"]

    history = await repository.list_runs(limit=10)
    assert len(history) == 1


async def test_report_query_returns_run_and_conflict_details(db_session: AsyncSession) -> None:
    """接口层用一次查询就能取齐日报的三要素（一致率、冲突数、冲突明细）。"""
    owner_id = await _make_principal(db_session)
    await _make_ticket(
        db_session,
        ticket_no="FP-REPORT-Q-1",
        status="待评审",
        tapd_status_raw="已关闭",
        owner_id=owner_id,
    )
    await _make_ticket(
        db_session,
        ticket_no="FP-REPORT-Q-2",
        status="分析中",
        tapd_status_raw="新建",
        owner_id=owner_id,
    )
    worker = _worker(
        db_session,
        StubTapd([_issue("FP-REPORT-Q-1", "已关闭"), _issue("FP-REPORT-Q-2", "新建")]),
    )
    await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)

    repository = ReconcileRepository(db_session)
    report = await repository.get_report()
    assert report is not None
    payload = report.to_payload()
    assert payload["run_date"] == RUN_DATE.isoformat()
    assert payload["status"] == RECONCILE_STATUS_SUCCEEDED
    assert payload["consistency_rate"] == 1.0
    assert payload["conflicts"] == 1
    assert payload["conflict_details"][0]["ticket_no"] == "FP-REPORT-Q-1"

    # 按日期取同一份结果
    by_date = await repository.get_report(run_date=RUN_DATE)
    assert by_date is not None
    assert by_date.run.id == report.run.id


async def test_reconcile_runs_are_persisted_in_the_table(db_session: AsyncSession) -> None:
    """对账作业状态落在表里（``reconcile_runs``），接口层可直接读。"""
    owner_id = await _make_principal(db_session)
    await _make_ticket(
        db_session,
        ticket_no="FP-TABLE-1",
        status="分析中",
        tapd_status_raw="新建",
        owner_id=owner_id,
    )
    worker = _worker(db_session, StubTapd([_issue("FP-TABLE-1", "新建")]))
    await worker.run_once(trigger=RECONCILE_TRIGGER_MANUAL, session=db_session)

    row = (
        await db_session.execute(
            select(
                ReconcileRun.run_date,
                ReconcileRun.trigger,
                ReconcileRun.status,
                ReconcileRun.total,
                ReconcileRun.consistent,
                ReconcileRun.consistency_rate,
            ).where(ReconcileRun.run_date == RUN_DATE)
        )
    ).one()
    assert row.trigger == RECONCILE_TRIGGER_MANUAL
    assert row.status == RECONCILE_STATUS_SUCCEEDED
    assert row.total == 1
    assert row.consistent == 1
    assert float(row.consistency_rate) == 1.0

    conflict_count = (
        await db_session.execute(
            select(func.count())
            .select_from(ReconcileConflict)
            .where(ReconcileConflict.run_id == ReconcileRun.id)
        )
    ).scalar_one()
    assert conflict_count == 0


async def test_same_day_runs_overwrite_instead_of_piling_up(db_session: AsyncSession) -> None:
    """同一天只留一份对账结果 —— 手动触发覆盖当天的定时结果。"""
    owner_id = await _make_principal(db_session)
    await _make_ticket(
        db_session,
        ticket_no="FP-ONCE-1",
        status="分析中",
        tapd_status_raw="新建",
        owner_id=owner_id,
    )
    worker = _worker(db_session, StubTapd([_issue("FP-ONCE-1", "新建")]))

    await worker.run_once(trigger=RECONCILE_TRIGGER_SCHEDULED, session=db_session)
    await worker.run_once(trigger=RECONCILE_TRIGGER_MANUAL, session=db_session)

    rows = (
        await db_session.execute(
            select(ReconcileRun.id, ReconcileRun.trigger).where(ReconcileRun.run_date == RUN_DATE)
        )
    ).all()
    assert len(rows) == 1
    assert rows[0].trigger == RECONCILE_TRIGGER_MANUAL


# ---------------------------------------------------------------------------
# 领域层纯函数（不依赖数据库）
# ---------------------------------------------------------------------------
def test_summarize_excludes_conflicts_from_denominator() -> None:
    """分母 = 非冲突工单数。"""
    verdicts = [
        classify_ticket(_pair("FP-1", "分析中", "新建")),
        classify_ticket(_pair("FP-2", "待评审", "已关闭")),
        classify_ticket(_pair("FP-3", "分析中", "新建")),
    ]
    summary = summarize(verdicts)
    assert summary.total == 2
    assert summary.consistent == 2
    assert summary.conflict_count == 1
    assert summary.consistency_rate == 1.0


def test_empty_sample_is_not_zero_percent() -> None:
    """无样本时一致率是 None 而不是 0 ——「无样本」不是「0% 一致」。"""
    summary = summarize([])
    assert summary.consistency_rate is None
    assert summary.meets_threshold is True
