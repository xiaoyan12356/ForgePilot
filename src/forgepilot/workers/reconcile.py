"""TAPD 状态对账作业（proposal AC-10 / design §7.4「状态对账」门禁）。

对账作业的定位：**每日定时跑一次，同时支持手动触发**。它做四件事：

1. **拉取**：从 TAPD 取工单（默认全量；可按变更时间增量）。
2. **折算比对**：按 §2.3.7 的映射表把 TAPD 状态折算成本地状态，与本地实际状态
   比对，算出一致率。
3. **告警**：冲突项（TAPD 关闭但本地待评审等）**100% 产生告警**，且
   **不计入一致率分母** —— 冲突是需要人判断的状态，混进分母只会稀释告警信号。
4. **回写**：把本地状态回写到 TAPD，**只写白名单里的 4 个值**。

降级（design §8.2 的 TAPD 行）：TAPD 不可用时**不产出对账结果**——
既没有 TAPD 侧的状态可比，也就没有一致率可言。此时作业状态记为
``degraded``，日报里的对账结果沿用上一次成功的记录，而不是拿旧数据算出
一个假的低一致率。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import (
    RECONCILE_STATUS_DEGRADED,
    RECONCILE_STATUS_SUCCEEDED,
    RECONCILE_TRIGGER_SCHEDULED,
)
from forgepilot.adapters.errors import AdapterError
from forgepilot.adapters.tapd import TapdAdapter
from forgepilot.common.observability.logging import log_event
from forgepilot.common.observability.metrics import (
    observe_reconcile_conflict,
    observe_reconcile_consistency,
    observe_reconcile_run,
)
from forgepilot.domain.tickets.reconcile import (
    CONSISTENCY_THRESHOLD,
    ConflictDetail,
    ReconcileRepository,
    ReconcileRunDraft,
    TicketStatusPair,
    TicketVerdict,
    classify_ticket,
    summarize,
    write_back_target,
)

logger = logging.getLogger(__name__)

#: 每日定时作业的默认间隔（秒）—— 24 小时
DEFAULT_INTERVAL_SECONDS = 24 * 60 * 60

#: 告警回调：(冲突明细, 本次对账报告)
AlertCallback = Callable[[ConflictDetail, "ReconcileReport"], None]


@dataclass(frozen=True)
class ReconcileReport:
    """一次对账作业的结果 —— 即**日报**。

    日报的三要素（AC-10）：一致率、冲突数、冲突明细。
    """

    #: 对账日
    run_date: date
    #: 触发方式：``scheduled`` / ``manual``
    trigger: str
    #: 作业状态：``succeeded`` / ``degraded`` / ``failed``
    status: str
    #: 计入一致率分母的工单数（**不含**冲突项）
    total: int
    #: 一致的工单数
    consistent: int
    #: 一致率（0~1）；无样本时为 None
    consistency_rate: float | None
    #: 冲突明细
    conflicts: tuple[ConflictDetail, ...] = ()
    #: 回写到 TAPD 的工单数
    written_back: int = 0
    #: 状态在回写白名单内、因而允许回写的工单数（``written_back`` ≤ 它）
    write_back_candidates: int = 0
    #: 失败项数
    failures: int = 0
    #: 失败原因摘要（降级时说明为什么没有对账结果）
    detail: dict[str, Any] = field(default_factory=dict)
    #: 作业耗时（秒）
    duration_seconds: float = 0.0

    @property
    def conflict_count(self) -> int:
        return len(self.conflicts)

    @property
    def ok(self) -> bool:
        """作业是否正常完成（未降级、未失败）。"""
        return self.status == RECONCILE_STATUS_SUCCEEDED

    @property
    def meets_threshold(self) -> bool:
        """一致率是否达到 AC-10 的 99% 门槛。"""
        if self.consistency_rate is None:
            return True
        return self.consistency_rate >= CONSISTENCY_THRESHOLD

    def to_payload(self) -> dict[str, Any]:
        """日报载荷（接口层直接用）。"""
        return {
            "run_date": self.run_date.isoformat(),
            "trigger": self.trigger,
            "status": self.status,
            "total": self.total,
            "consistent": self.consistent,
            "consistency_rate": self.consistency_rate,
            "conflicts": self.conflict_count,
            "conflict_details": [conflict.to_payload() for conflict in self.conflicts],
            "written_back": self.written_back,
            "write_back_candidates": self.write_back_candidates,
            "failures": self.failures,
            "detail": self.detail,
            "duration_seconds": self.duration_seconds,
        }


class ReconcileWorker:
    """TAPD 状态对账作业。

    对账**只读本地状态**、不回写本地状态 —— 需要改本地状态的场景由同步作业
    （:mod:`forgepilot.orchestration.sync.service`）负责。对账只做「核对 +
    回写到 TAPD」，这样两条链路的职责不重叠。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        adapter: TapdAdapter,
        *,
        workspace_id: str,
        alert: AlertCallback | None = None,
        clock: Callable[[], float] = time.monotonic,
        today: Callable[[], date] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._adapter = adapter
        self._workspace_id = workspace_id
        self._alert = alert
        self._clock = clock
        self._today = today or (lambda: datetime.now(UTC).date())

    # -- 对外 ----------------------------------------------------------------
    async def run_once(
        self,
        *,
        trigger: str = RECONCILE_TRIGGER_SCHEDULED,
        changed_since: str | None = None,
        session: AsyncSession | None = None,
    ) -> ReconcileReport:
        """跑一次对账。

        ``trigger`` 为 ``manual`` 即**手动触发**；``scheduled`` 是每日定时作业。
        传入 ``session`` 时由调用方持有事务（本方法不提交）。
        """
        started = self._clock()
        if session is not None:
            return await self._run(
                session, trigger=trigger, changed_since=changed_since, started=started
            )
        async with self._session_factory() as owned, owned.begin():
            return await self._run(
                owned, trigger=trigger, changed_since=changed_since, started=started
            )

    async def run_forever(
        self,
        *,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        stop_event: asyncio.Event | None = None,
        max_iterations: int | None = None,
        changed_since: str | None = None,
    ) -> None:
        """每日定时作业的常驻循环，直到 ``stop_event`` 被置位。

        循环体与手动触发**走同一条代码路径**（``run_once``）—— 定时跑出来的
        结果与手动跑出来的结果口径完全一致，不会出现「手动能查、定时查不到」。
        """
        iterations = 0
        while stop_event is None or not stop_event.is_set():
            report = await self.run_once(
                trigger=RECONCILE_TRIGGER_SCHEDULED, changed_since=changed_since
            )
            log_event(
                logger,
                "reconcile.cycle",
                level=logging.INFO if report.ok else logging.WARNING,
                error_code=None if report.ok else "RECONCILE_DEGRADED",
            )
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                return
            if stop_event is not None:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
                except TimeoutError:
                    continue
            else:
                await asyncio.sleep(interval_seconds)

    # -- 内部 ----------------------------------------------------------------
    async def _run(
        self,
        session: AsyncSession,
        *,
        trigger: str,
        changed_since: str | None,
        started: float,
    ) -> ReconcileReport:
        run_date = self._today()
        repository = ReconcileRepository(session)

        try:
            issues = await self._fetch_issues(changed_since)
        except AdapterError as exc:
            # 降级：没有 TAPD 侧状态就没有一致率可言 —— 不产出对账结果，
            # 只记一次降级作业，日报沿用上一次成功的记录
            report = ReconcileReport(
                run_date=run_date,
                trigger=trigger,
                status=RECONCILE_STATUS_DEGRADED,
                total=0,
                consistent=0,
                consistency_rate=None,
                detail={"reason": f"TAPD 不可用：{exc}"},
                duration_seconds=self._clock() - started,
            )
            await repository.save_run(
                ReconcileRunDraft(
                    run_date=report.run_date,
                    trigger=report.trigger,
                    total=0,
                    consistent=0,
                    conflicts=0,
                    consistency_rate=None,
                    detail=report.detail,
                    status=RECONCILE_STATUS_DEGRADED,
                    started_at=datetime.now(UTC),
                    finished_at=datetime.now(UTC),
                )
            )
            observe_reconcile_run(trigger, report.status)
            log_event(
                logger,
                "reconcile.degraded",
                level=logging.WARNING,
                error_code="DEPENDENCY_UNAVAILABLE",
            )
            return report

        pairs = await self._build_pairs(session, issues)
        verdicts = [classify_ticket(pair) for pair in pairs]
        summary = summarize(verdicts)
        written_back = await self._write_back(verdicts)

        run_id = await repository.save_run(
            ReconcileRunDraft(
                run_date=run_date,
                trigger=trigger,
                total=summary.total,
                consistent=summary.consistent,
                conflicts=summary.conflict_count,
                consistency_rate=summary.consistency_rate,
                written_back=written_back,
                failures=0,
                detail={},
                status=RECONCILE_STATUS_SUCCEEDED,
                started_at=datetime.now(UTC),
                finished_at=datetime.now(UTC),
            )
        )
        await repository.save_conflicts(run_id, summary.conflicts)

        report = ReconcileReport(
            run_date=run_date,
            trigger=trigger,
            status=RECONCILE_STATUS_SUCCEEDED,
            total=summary.total,
            consistent=summary.consistent,
            consistency_rate=summary.consistency_rate,
            conflicts=summary.conflicts,
            written_back=written_back,
            write_back_candidates=summary.write_back_candidates,
            detail={},
            duration_seconds=self._clock() - started,
        )

        # 冲突项 100% 告警：逐条告警，不做抽样、不做聚合降级
        await self._alert_conflicts(repository, run_id, report)

        observe_reconcile_run(trigger, report.status)
        observe_reconcile_consistency(trigger, report.consistency_rate)
        log_event(
            logger,
            "reconcile.completed",
            level=logging.INFO if report.meets_threshold else logging.WARNING,
            error_code=None if report.meets_threshold else "RECONCILE_RATE_BELOW_THRESHOLD",
        )
        return report

    async def _fetch_issues(self, changed_since: str | None) -> list[dict[str, Any]]:
        """拉取 TAPD 工单。"""
        response = await self._adapter.fetch_changed_issues(
            workspace_id=self._workspace_id,
            changed_since=changed_since,
            idempotency_key=f"tapd-reconcile-{changed_since or 'full'}",
        )
        return _extract_issues(response.body)

    async def _build_pairs(
        self, session: AsyncSession, issues: Sequence[dict[str, Any]]
    ) -> list[TicketStatusPair]:
        """把 TAPD 侧状态与本地工单配成对。

        以**本地工单**为基准遍历：样本是「TAPD 与本地都知道的工单」
        （``tapd_status_raw`` 非空），以本地为准才不会漏掉「TAPD 侧没有这张单」
        的情况（那本身是冲突）。
        """
        repository = ReconcileRepository(session)
        local_pairs = await repository.list_local_status_pairs()
        tapd_by_no: dict[str, str] = {}
        for issue in issues:
            ticket_no = str(issue.get("ticket_no") or issue.get("id") or "")
            if not ticket_no:
                continue
            tapd_by_no[ticket_no] = str(issue.get("status", ""))

        pairs: list[TicketStatusPair] = []
        for pair in local_pairs:
            tapd_status = tapd_by_no.get(pair.ticket_no)
            if tapd_status is None:
                # TAPD 侧没拉到：可能是本次只取了增量，也可能是这张单真的不在了。
                # 增量拉取时不能把「没拉到」当成「不存在」，因此这种情况按
                # 本地已记录的 TAPD 原始状态比对。
                tapd_status = pair.tapd_status
            pairs.append(
                TicketStatusPair(
                    ticket_no=pair.ticket_no,
                    local_status=pair.local_status,
                    tapd_status=tapd_status,
                )
            )
        return pairs

    async def _write_back(self, verdicts: Sequence[TicketVerdict]) -> int:
        """把本地状态回写到 TAPD。

        **只回写白名单里的 4 个值**（§2.3.7）—— 其余本地状态一律不回写，
        防止双向同步互相覆盖。冲突项不回写：对账的价值就在于把冲突暴露给人，
        而不是替人做决定。

        回写失败只记日志不中断：一张单回写不上去不应该让整轮对账失败。
        """
        written = 0
        for verdict in verdicts:
            if verdict.conflict is not None:
                continue
            target = write_back_target(verdict.local_status)
            if target is None:
                continue
            try:
                await self._adapter.update_issue_status(
                    workspace_id=self._workspace_id,
                    issue_id=verdict.ticket_no,
                    status=target,
                    forgepilot_task_no=f"reconcile/{verdict.ticket_no}",
                    idempotency_key=f"tapd-reconcile-writeback-{verdict.ticket_no}",
                )
            except AdapterError as exc:
                log_event(
                    logger,
                    "reconcile.write_back_failed",
                    level=logging.WARNING,
                    ticket_no=verdict.ticket_no,
                    error_code=exc.error_code,
                )
                continue
            written += 1
        return written

    async def _alert_conflicts(
        self,
        repository: ReconcileRepository,
        run_id: uuid.UUID,
        report: ReconcileReport,
    ) -> None:
        """逐条告警冲突项。

        AC-10 要求「冲突项 100% 产生告警」—— 因此**逐条**告警：
        聚合上报（「有 37 条冲突」）在数量上无法定位到单，人还得回查，
        达不到「100% 可定位」的告警效果。

        告警后把冲突标记为 ``alerted`` —— 库里留有「哪条冲突没告警过」的可核对凭据。
        """
        alerted: list[str] = []
        for conflict in report.conflicts:
            observe_reconcile_conflict(conflict.kind)
            log_event(
                logger,
                "reconcile.conflict",
                level=logging.ERROR,
                ticket_no=conflict.ticket_no,
                error_code="TAPD_STATUS_CONFLICT",
            )
            if self._alert is not None:
                self._alert(conflict, report)
            alerted.append(conflict.ticket_no)
        await repository.mark_alerted(run_id, alerted)


def _extract_issues(payload: Any) -> list[dict[str, Any]]:
    """从 TAPD 响应里取出工单列表（与同步作业同一口径）。"""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    issues = payload.get("issues")
    if isinstance(issues, list):
        return [item for item in issues if isinstance(item, dict)]
    return []


__all__ = [
    "DEFAULT_INTERVAL_SECONDS",
    "ReconcileReport",
    "ReconcileWorker",
]
