"""TAPD 状态对账的领域逻辑（proposal AC-10 / design §7.4「状态对账」门禁）。

对账与同步是**两条方向相反的链路**：

============  ==========================  ==========================
链路          方向                          触发
============  ==========================  ==========================
同步          TAPD → 本地                  TAPD 侧有人改了工单
对账          本地 ↔ TAPD 双向核对 + 回写    每日定时 / 手动触发
============  ==========================  ==========================

对账的口径（proposal AC-10 原文）：

1. **一致率 ≥ 99%** —— 本地状态与 TAPD 状态按 §2.3.7 映射表折算后一致的比例。
2. **冲突项单独告警，不计入一致率分母** —— 冲突是「需要人判断」的状态，
   把它算进分母等于用噪声稀释告警信号。
3. **回写只写白名单里的 4 个值** —— 其余本地状态一律不回写。

判定「一致」的四种形态：

- **相符**：映射表折算出的本地状态 == 本地当前状态。
- **本地领先**：TAPD 还没跟上本地（如 TAPD 仍「已指派」而本地已「修复中」）。
  这是 ForgePilot 正常推进的结果，**不算不一致** —— 否则每一张在修的单
  都会被算成不一致，一致率永远是 0。
- **一般不一致**：映射表给出了明确目标状态，本地却不是这个状态，且本地并不
  领先。**计入一致率分母** —— 这正是拉低一致率的那部分。
- **冲突**：映射表自己落入冲突分支（TAPD 已关闭而本地在待评审、状态未收录等）。
  **不计入分母**，且必须 100% 告警。

「本地领先」与「冲突」的边界由映射表本身划定：映射表折算出冲突时就是冲突，
折算出具体状态时再看本地是不是更靠后。本地状态枚举本身有严格的全序
（分析中 → 待修复·待补充 → 待修复·已就绪 → 修复中 → 待评审 → 已完成），
因此「更靠后」是可判定的。

**样本口径**：对账的样本是「TAPD 与本地都知道的工单」——
``tickets.tapd_status_raw`` 非空的工单。``tapd_status_raw`` 为空说明这张单
**从未从 TAPD 同步过**（本地新建、还没进 TAPD），拿它跟 TAPD 比没有意义。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import (
    RECONCILE_STATUS_RUNNING,
    ReconcileRun,
    Ticket,
)
from forgepilot.adapters.db.models import (
    ReconcileConflict as ReconcileConflictRow,
)
from forgepilot.adapters.tapd.mapping import (
    LOCAL_TO_TAPD_WHITELIST,
    can_write_back,
    map_tapd_status,
    tapd_value_for,
)

# --------------------------------------------------------------------------
# 冲突类别
# --------------------------------------------------------------------------
#: TAPD 已关闭而本地仍在待评审 —— §2.3.7 明确要求「不自动改，进入对账告警」
CONFLICT_CLOSED_IN_REVIEW = "closed_in_review"
#: TAPD 侧状态未收录 —— 未知状态不能猜
CONFLICT_UNKNOWN_STATUS = "unknown_status"
#: 本地工单在 TAPD 侧不存在
CONFLICT_MISSING_ON_TAPD = "missing_on_tapd"

CONFLICT_KINDS = (
    CONFLICT_CLOSED_IN_REVIEW,
    CONFLICT_UNKNOWN_STATUS,
    CONFLICT_MISSING_ON_TAPD,
)

# --------------------------------------------------------------------------
# 本地状态的全序（用于判定「本地领先」）
# --------------------------------------------------------------------------
#: 本地工单状态的推进顺序。前面的状态比后面的「靠后」。
#: 「失败」是旁路状态（可回到分析中），因此放在最后单独处理。
_LOCAL_ORDER: tuple[str, ...] = (
    "分析中",
    "待修复·待补充",
    "待修复·已就绪",
    "修复中",
    "待评审",
    "已完成",
)

#: AC-10 的一致率门槛
CONSISTENCY_THRESHOLD = 0.99


def _local_rank(status: str) -> int:
    """本地状态的推进序号；未知状态返回 -1（视为「不比任何状态靠前」）。"""
    try:
        return _LOCAL_ORDER.index(status)
    except ValueError:
        return -1


def is_local_ahead(mapped_status: str, local_status: str) -> bool:
    """本地状态是否比映射表折算出的状态更靠后。

    「本地领先」不算不一致 —— TAPD 侧没跟上本地是 ForgePilot 正常推进的
    结果，把它算成不一致会让一致率恒为 0，AC-10 的 99% 门槛就永远没有意义。
    """
    mapped_rank = _local_rank(mapped_status)
    local_rank = _local_rank(local_status)
    if mapped_rank < 0 or local_rank < 0:
        return False
    return local_rank > mapped_rank


@dataclass(frozen=True)
class TicketStatusPair:
    """参与对账的一条工单状态对（本地 + TAPD）。"""

    ticket_no: str
    local_status: str
    #: TAPD 侧原始状态；``None`` 表示 TAPD 侧没有这张单
    tapd_status: str | None


@dataclass(frozen=True)
class ConflictDetail:
    """一条对账冲突。"""

    ticket_no: str
    local_status: str
    tapd_status: str
    kind: str
    reason: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "ticket_no": self.ticket_no,
            "local_status": self.local_status,
            "tapd_status": self.tapd_status,
            "kind": self.kind,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class TicketVerdict:
    """一张工单的对账结论。

    ``consistent`` 为 True 时该单**计入**一致率分母且是一致的；
    为 False 时有两种可能：

    - ``conflict`` 不为 None → **冲突项**：不计入分母，且必须告警。
    - ``conflict`` 为 None → **一般不一致**：计入分母，拉低一致率。
    """

    ticket_no: str
    local_status: str
    tapd_status: str
    consistent: bool
    #: 折算出的本地状态（冲突时为 None）
    mapped_status: str | None = None
    #: 冲突明细（冲突项才有）
    conflict: ConflictDetail | None = None
    #: 不一致的原因（一般不一致才有）
    reason: str = ""


@dataclass(frozen=True)
class ReconcileSummary:
    """一次对账的统计结果。"""

    #: 计入一致率分母的工单数（**不含**冲突项）
    total: int = 0
    #: 一致的工单数
    consistent: int = 0
    #: 冲突明细
    conflicts: tuple[ConflictDetail, ...] = ()
    #: 状态在回写白名单内、因而允许回写到 TAPD 的工单数
    write_back_candidates: int = 0

    @property
    def conflict_count(self) -> int:
        return len(self.conflicts)

    @property
    def consistency_rate(self) -> float | None:
        """一致率（0~1）。分母为 0 时返回 ``None`` ——「无样本」不是「0% 一致」。"""
        if self.total == 0:
            return None
        return self.consistent / self.total

    @property
    def meets_threshold(self) -> bool:
        """是否达到 AC-10 的一致率门槛（≥ 99%）。

        无样本时**不判失败**：没有可比对的工单说明没有不一致，
        判失败只会让日报天天报警。
        """
        rate = self.consistency_rate
        if rate is None:
            return True
        return rate >= CONSISTENCY_THRESHOLD


def classify_ticket(pair: TicketStatusPair) -> TicketVerdict:
    """判定一张工单的对账结论。

    判定顺序刻意与「告警的重要性」一致：先看是不是**必须人处理**的冲突
    （TAPD 关闭而本地待评审、未收录状态），再看是不是本地领先，最后才是
    一般的不一致。

    冲突与不一致的区别（决定要不要计入一致率分母）：

    - **冲突** —— 映射表自己落入冲突分支，含义是「需要人判断，系统不能替人
      决定」。这类项**不计入分母**，但**100% 告警**（proposal AC-10）。
    - **不一致** —— 映射表给出了明确的目标状态，本地却不是这个状态，且本地
      并不领先。这类项**计入分母**：它们是真正拉低一致率的不一致，如果也
      排除掉，一致率就会永远接近 100%，99% 的门槛失去意义。
    """
    if pair.tapd_status is None:
        conflict = ConflictDetail(
            ticket_no=pair.ticket_no,
            local_status=pair.local_status,
            tapd_status="",
            kind=CONFLICT_MISSING_ON_TAPD,
            reason="TAPD 侧找不到这张工单",
        )
        return TicketVerdict(
            ticket_no=pair.ticket_no,
            local_status=pair.local_status,
            tapd_status="",
            consistent=False,
            conflict=conflict,
        )

    result = map_tapd_status(pair.tapd_status, local_status=pair.local_status)
    if result.conflict:
        kind = (
            CONFLICT_CLOSED_IN_REVIEW
            if pair.tapd_status.strip() == "已关闭"
            else CONFLICT_UNKNOWN_STATUS
        )
        conflict = ConflictDetail(
            ticket_no=pair.ticket_no,
            local_status=pair.local_status,
            tapd_status=pair.tapd_status,
            kind=kind,
            reason=result.reason,
        )
        return TicketVerdict(
            ticket_no=pair.ticket_no,
            local_status=pair.local_status,
            tapd_status=pair.tapd_status,
            consistent=False,
            conflict=conflict,
        )

    mapped = result.local_status or ""
    if mapped == pair.local_status:
        return TicketVerdict(
            ticket_no=pair.ticket_no,
            local_status=pair.local_status,
            tapd_status=pair.tapd_status,
            consistent=True,
            mapped_status=mapped,
        )

    if is_local_ahead(mapped, pair.local_status):
        # 本地领先：TAPD 没跟上本地，不是本地错了
        return TicketVerdict(
            ticket_no=pair.ticket_no,
            local_status=pair.local_status,
            tapd_status=pair.tapd_status,
            consistent=True,
            mapped_status=mapped,
        )

    # 一般的不一致：计入分母（拉低一致率），但不单独告警 ——
    # 告警的是「冲突项」，一般不一致由日报的一致率体现。
    return TicketVerdict(
        ticket_no=pair.ticket_no,
        local_status=pair.local_status,
        tapd_status=pair.tapd_status,
        consistent=False,
        mapped_status=mapped,
        reason=f"映射表折算为「{mapped}」，本地却是「{pair.local_status}」",
    )


def summarize(verdicts: list[TicketVerdict]) -> ReconcileSummary:
    """把逐单结论汇总成统计结果。

    冲突项**不进分母**（proposal AC-10）—— 分母是「非冲突的工单数」，
    其中包含一般不一致的工单（它们正是拉低一致率的那部分）。
    """
    conflicts: list[ConflictDetail] = []
    total = 0
    consistent = 0
    write_back_candidates = 0
    for verdict in verdicts:
        if verdict.conflict is not None:
            conflicts.append(verdict.conflict)
            continue
        total += 1
        if verdict.consistent:
            consistent += 1
        if can_write_back(verdict.local_status):
            write_back_candidates += 1
    return ReconcileSummary(
        total=total,
        consistent=consistent,
        conflicts=tuple(conflicts),
        write_back_candidates=write_back_candidates,
    )


def write_back_target(local_status: str) -> str | None:
    """本地状态对应的 TAPD 取值；不在白名单则返回 None（不回写）。

    薄薄一层包装是为了让「回写只写白名单里的 4 个值」这条约束**只有一处**
    实现 —— 调用方不必知道白名单在哪、怎么判。
    """
    return tapd_value_for(local_status)


def write_back_allowed(local_status: str) -> bool:
    """本地状态是否允许回写到 TAPD。"""
    return can_write_back(local_status)


# --------------------------------------------------------------------------
# 持久化与查询
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class ReconcileRunRecord:
    """一次对账作业的读出结构。"""

    id: uuid.UUID
    run_date: date
    trigger: str
    status: str
    total: int
    consistent: int
    conflicts: int
    consistency_rate: float | None
    written_back: int
    failures: int
    detail: dict[str, Any]
    started_at: datetime
    finished_at: datetime | None

    def to_payload(self) -> dict[str, Any]:
        """日报载荷（接口层直接用）。"""
        rate = self.consistency_rate
        return {
            "id": str(self.id),
            "run_date": self.run_date.isoformat(),
            "trigger": self.trigger,
            "status": self.status,
            "total": self.total,
            "consistent": self.consistent,
            "conflicts": self.conflicts,
            "consistency_rate": float(rate) if rate is not None else None,
            "written_back": self.written_back,
            "failures": self.failures,
            "detail": self.detail,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


@dataclass(frozen=True)
class ReconcileConflictRecord:
    """一条冲突明细的读出结构。"""

    id: uuid.UUID
    run_id: uuid.UUID
    ticket_no: str
    local_status: str
    tapd_status: str
    kind: str
    reason: str
    alerted: bool

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "run_id": str(self.run_id),
            "ticket_no": self.ticket_no,
            "local_status": self.local_status,
            "tapd_status": self.tapd_status,
            "kind": self.kind,
            "reason": self.reason,
            "alerted": self.alerted,
        }


@dataclass(frozen=True)
class ReconcileReportRecord:
    """一份完整的对账日报（作业记录 + 冲突明细）。

    接口层直接把它序列化成响应体 —— 日报的三要素（一致率、冲突数、冲突明细）
    一次取齐，不用接口层拼两次查询。
    """

    run: ReconcileRunRecord
    conflicts: tuple[ReconcileConflictRecord, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        payload = self.run.to_payload()
        payload["conflict_details"] = [conflict.to_payload() for conflict in self.conflicts]
        return payload


@dataclass
class ReconcileRunDraft:
    """一次对账作业的待写入内容。"""

    run_date: date
    trigger: str
    total: int
    consistent: int
    conflicts: int
    consistency_rate: float | None
    written_back: int = 0
    failures: int = 0
    detail: dict[str, Any] = field(default_factory=dict)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    status: str = RECONCILE_STATUS_RUNNING


class ReconcileRepository:
    """对账结果的仓储。

    领域层只返回**dataclass 记录**，不返回 ORM 实体 —— 会话绑定在连接上时
    实体属性访问会失败。
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save_run(self, draft: ReconcileRunDraft) -> uuid.UUID:
        """写入（或覆盖）一次对账作业记录。

        同一天只留一份结果：手动触发覆盖当天的定时结果。
        """
        existing = await self._find_run_id(draft.run_date)
        now = datetime.now(UTC)
        if existing is None:
            run_id = uuid.uuid4()
            await self._session.execute(
                insert(ReconcileRun).values(
                    id=run_id,
                    run_date=draft.run_date,
                    trigger=draft.trigger,
                    status=draft.status,
                    total=draft.total,
                    consistent=draft.consistent,
                    conflicts=draft.conflicts,
                    consistency_rate=draft.consistency_rate,
                    written_back=draft.written_back,
                    failures=draft.failures,
                    detail=draft.detail,
                    started_at=draft.started_at or now,
                    finished_at=draft.finished_at,
                    created_at=now,
                    updated_at=now,
                )
            )
            return run_id

        await self._session.execute(
            update(ReconcileRun)
            .where(ReconcileRun.id == existing)
            .values(
                trigger=draft.trigger,
                status=draft.status,
                total=draft.total,
                consistent=draft.consistent,
                conflicts=draft.conflicts,
                consistency_rate=draft.consistency_rate,
                written_back=draft.written_back,
                failures=draft.failures,
                detail=draft.detail,
                started_at=draft.started_at or now,
                finished_at=draft.finished_at,
                updated_at=now,
            )
        )
        return existing

    async def save_conflicts(
        self, run_id: uuid.UUID, conflicts: tuple[ConflictDetail, ...]
    ) -> None:
        """写入冲突明细。

        已有的同 run 冲突先删掉 —— 覆盖同一天的日报时，冲突明细也要跟着换，
        否则会残留上一轮的冲突。
        """
        await self._session.execute(
            delete(ReconcileConflictRow).where(ReconcileConflictRow.run_id == run_id)
        )
        now = datetime.now(UTC)
        for conflict in conflicts:
            await self._session.execute(
                insert(ReconcileConflictRow).values(
                    id=uuid.uuid4(),
                    run_id=run_id,
                    ticket_no=conflict.ticket_no,
                    local_status=conflict.local_status,
                    tapd_status=conflict.tapd_status,
                    kind=conflict.kind,
                    reason=conflict.reason,
                    alerted=False,
                    created_at=now,
                    updated_at=now,
                )
            )

    async def mark_alerted(self, run_id: uuid.UUID, ticket_nos: list[str]) -> None:
        """标记冲突项已告警。

        这是「冲突项 100% 产生告警」的可核对凭据：日报里每一条冲突都能
        查到它是否已告警过。
        """
        if not ticket_nos:
            return
        await self._session.execute(
            update(ReconcileConflictRow)
            .where(
                ReconcileConflictRow.run_id == run_id,
                ReconcileConflictRow.ticket_no.in_(ticket_nos),
            )
            .values(alerted=True, updated_at=datetime.now(UTC))
        )

    async def get_run_by_date(self, run_date: date) -> ReconcileRunRecord | None:
        """取某一天的对账结果。"""
        row = (
            await self._session.execute(
                select(
                    ReconcileRun.id,
                    ReconcileRun.run_date,
                    ReconcileRun.trigger,
                    ReconcileRun.status,
                    ReconcileRun.total,
                    ReconcileRun.consistent,
                    ReconcileRun.conflicts,
                    ReconcileRun.consistency_rate,
                    ReconcileRun.written_back,
                    ReconcileRun.failures,
                    ReconcileRun.detail,
                    ReconcileRun.started_at,
                    ReconcileRun.finished_at,
                ).where(ReconcileRun.run_date == run_date)
            )
        ).one_or_none()
        return None if row is None else _to_run_record(row)

    async def get_latest_run(self) -> ReconcileRunRecord | None:
        """取最近一次对账结果。"""
        row = (
            await self._session.execute(
                select(
                    ReconcileRun.id,
                    ReconcileRun.run_date,
                    ReconcileRun.trigger,
                    ReconcileRun.status,
                    ReconcileRun.total,
                    ReconcileRun.consistent,
                    ReconcileRun.conflicts,
                    ReconcileRun.consistency_rate,
                    ReconcileRun.written_back,
                    ReconcileRun.failures,
                    ReconcileRun.detail,
                    ReconcileRun.started_at,
                    ReconcileRun.finished_at,
                )
                .order_by(ReconcileRun.run_date.desc())
                .limit(1)
            )
        ).one_or_none()
        return None if row is None else _to_run_record(row)

    async def list_runs(self, *, limit: int = 30) -> list[ReconcileRunRecord]:
        """列出对账作业历史（最近的在前）。"""
        rows = (
            await self._session.execute(
                select(
                    ReconcileRun.id,
                    ReconcileRun.run_date,
                    ReconcileRun.trigger,
                    ReconcileRun.status,
                    ReconcileRun.total,
                    ReconcileRun.consistent,
                    ReconcileRun.conflicts,
                    ReconcileRun.consistency_rate,
                    ReconcileRun.written_back,
                    ReconcileRun.failures,
                    ReconcileRun.detail,
                    ReconcileRun.started_at,
                    ReconcileRun.finished_at,
                )
                .order_by(ReconcileRun.run_date.desc())
                .limit(limit)
            )
        ).all()
        return [_to_run_record(row) for row in rows]

    async def get_report(self, *, run_date: date | None = None) -> ReconcileReportRecord | None:
        """取一份完整的对账日报（作业记录 + 冲突明细）。

        ``run_date`` 为空表示取最近一次。接口层直接用这个方法返回日报 ——
        「对账结果与每日对账任务状态可经接口查询」落在这里，不需要接口层
        自己拼两次查询。
        """
        run = (
            await self.get_run_by_date(run_date)
            if run_date is not None
            else await self.get_latest_run()
        )
        if run is None:
            return None
        conflicts = await self.list_conflicts(run.id)
        return ReconcileReportRecord(run=run, conflicts=tuple(conflicts))

    async def list_conflicts(self, run_id: uuid.UUID) -> list[ReconcileConflictRecord]:
        """列出一次对账的冲突明细。"""
        rows = (
            await self._session.execute(
                select(
                    ReconcileConflictRow.id,
                    ReconcileConflictRow.run_id,
                    ReconcileConflictRow.ticket_no,
                    ReconcileConflictRow.local_status,
                    ReconcileConflictRow.tapd_status,
                    ReconcileConflictRow.kind,
                    ReconcileConflictRow.reason,
                    ReconcileConflictRow.alerted,
                )
                .where(ReconcileConflictRow.run_id == run_id)
                .order_by(ReconcileConflictRow.ticket_no)
            )
        ).all()
        return [
            ReconcileConflictRecord(
                id=row.id,
                run_id=row.run_id,
                ticket_no=row.ticket_no,
                local_status=row.local_status,
                tapd_status=row.tapd_status,
                kind=row.kind,
                reason=row.reason,
                alerted=row.alerted,
            )
            for row in rows
        ]

    async def list_local_status_pairs(self) -> list[TicketStatusPair]:
        """取参与对账的本地工单状态（样本）。

        **只取 ``tapd_status_raw`` 非空的工单** —— ``tapd_status_raw`` 记录的是
        这张单上次从 TAPD 同步到的原始状态（design §4.2.1：「TAPD 原始状态，
        用于对账」）。它是空的说明这张单**从未从 TAPD 同步过**（本地新建、
        还没进过 TAPD），拿它跟 TAPD 比没有意义 —— 它不是「状态对不上」，
        是「根本还没开始对账」。

        因此对账的样本是「TAPD 与本地都知道的工单」；只在一边存在的单，
        由 ``missing_on_tapd`` 冲突项单独提示，不进一致率分母。

        只取状态与 TAPD 原始状态两列 —— 显式列投影，不返回 ORM 实体。
        """
        rows = (
            await self._session.execute(
                select(Ticket.ticket_no, Ticket.status, Ticket.tapd_status_raw).where(
                    Ticket.tapd_status_raw.is_not(None)
                )
            )
        ).all()
        return [
            TicketStatusPair(
                ticket_no=row.ticket_no,
                local_status=row.status,
                tapd_status=row.tapd_status_raw,
            )
            for row in rows
        ]

    async def _find_run_id(self, run_date: date) -> uuid.UUID | None:
        row = (
            await self._session.execute(
                select(ReconcileRun.id).where(ReconcileRun.run_date == run_date)
            )
        ).one_or_none()
        return None if row is None else row[0]


def _to_run_record(row: Any) -> ReconcileRunRecord:
    rate = row.consistency_rate
    return ReconcileRunRecord(
        id=row.id,
        run_date=row.run_date,
        trigger=row.trigger,
        status=row.status,
        total=row.total,
        consistent=row.consistent,
        conflicts=row.conflicts,
        consistency_rate=float(rate) if rate is not None else None,
        written_back=row.written_back,
        failures=row.failures,
        detail=row.detail or {},
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


__all__ = [
    "CONFLICT_CLOSED_IN_REVIEW",
    "CONFLICT_KINDS",
    "CONFLICT_MISSING_ON_TAPD",
    "CONFLICT_UNKNOWN_STATUS",
    "CONSISTENCY_THRESHOLD",
    "LOCAL_TO_TAPD_WHITELIST",
    "ConflictDetail",
    "ReconcileConflictRecord",
    "ReconcileReportRecord",
    "ReconcileRepository",
    "ReconcileRunDraft",
    "ReconcileRunRecord",
    "ReconcileSummary",
    "TicketStatusPair",
    "TicketVerdict",
    "classify_ticket",
    "is_local_ahead",
    "summarize",
    "write_back_allowed",
    "write_back_target",
]
