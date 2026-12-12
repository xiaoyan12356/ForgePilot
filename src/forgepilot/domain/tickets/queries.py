"""工单查询（design §3.3 查询接口）。

**权限过滤写在 SQL 条件里**，不在应用层后置过滤（design §3.3 列表接口要点、
EDGE-19）：越权单据**不得出现在分页结果中**，而且 ``items`` 的长度与
``has_more`` 都不能泄露越权单据的数量 —— 后置过滤会让「一页 20 条里其实只有
3 条是我的」这种信息从长度里读出来。

三条可见性口径（与 :mod:`forgepilot.domain.authz.capabilities` 的 ``can_view``
规则一致）：

=============  ==========================================================
owner 参数      含义
=============  ==========================================================
``我``（默认）  我是负责人，或我是代理人（deputy）
``模块``        我是该单所属模块的 owner（我能合入的单）
``全部``        上面两者的并集
=============  ==========================================================
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, cast

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import OutboxEvent, Ticket, TicketRound
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.common.pagination import Cursor, Page
from forgepilot.domain.tickets.transitions import allowed_commands as legal_commands

# --- 页签 -------------------------------------------------------------------
TAB_ALL = "全部"
TAB_ANALYZING = "分析中"
TAB_NEED_REPAIR = "待修复"
TAB_FIXING = "修复中"
TAB_IN_REVIEW = "待评审"
TAB_DONE = "已完成"
TAB_FAILED = "失败"

#: 页签 → 状态集合。页签是「给人看的分组」，状态才是库里存的值。
TAB_STATUSES: dict[str, tuple[str, ...]] = {
    TAB_ALL: (),
    TAB_ANALYZING: ("分析中",),
    TAB_NEED_REPAIR: ("待修复·待补充", "待修复·已就绪"),
    TAB_FIXING: ("修复中",),
    TAB_IN_REVIEW: ("待评审",),
    TAB_DONE: ("已完成",),
    TAB_FAILED: ("失败",),
}

TABS: tuple[str, ...] = tuple(TAB_STATUSES)

# --- owner 口径 --------------------------------------------------------------
OWNER_ME = "我"
OWNER_MODULE = "模块"
OWNER_ALL = "全部"
OWNERS: tuple[str, ...] = (OWNER_ME, OWNER_MODULE, OWNER_ALL)


class InvalidQueryError(ValueError):
    """查询参数非法（页签 / owner 取值未知）。"""


@dataclass(frozen=True)
class TicketListQuery:
    """工单列表的查询条件。"""

    tab: str = TAB_ALL
    module: str | None = None
    keyword: str | None = None
    owner: str = OWNER_ME
    cursor: Cursor | None = None
    limit: int = 20


#: 列表项的列投影。
#:
#: 显式列出列而不是 ``select(Ticket)`` —— 会话绑定在连接上时，实体查询返回的
#: 是「列名不可用」的行，按属性名取列会抛 ``AttributeError``。
SUMMARY_COLUMNS = (
    Ticket.id,
    Ticket.ticket_no,
    Ticket.title,
    Ticket.module,
    Ticket.status,
    Ticket.current_round,
    Ticket.version,
    Ticket.owner_principal_id,
    Ticket.updated_at,
)


@dataclass(frozen=True)
class TicketSummaryRecord:
    """列表项（design §3.3 列表返回）。"""

    id: uuid.UUID
    ticket_no: str
    title: str
    module: str
    status: str
    current_round: int
    version: int
    owner_principal_id: uuid.UUID
    updated_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "ticket_no": self.ticket_no,
            "title": self.title,
            "module": self.module,
            "status": self.status,
            "current_round": self.current_round,
            "version": self.version,
            "owner_principal_id": str(self.owner_principal_id),
            "updated_at": self.updated_at.isoformat(),
        }


@dataclass(frozen=True)
class TicketDetailRecord:
    """工单详情。"""

    summary: TicketSummaryRecord
    status_reason: str | None = None
    tapd_status_raw: str | None = None
    triage_state: str = "pending"
    triage_gaps: list[dict[str, Any]] = field(default_factory=list)
    triage_failure_kind: str | None = None
    affected_version: str | None = None
    reproduce_condition: str | None = None
    expected_behavior: str | None = None
    target_branch: str | None = None
    target_repo: str | None = None
    external_closed: bool = False
    external_merged: bool = False
    merged_pr_id: uuid.UUID | None = None
    created_at: datetime | None = None
    #: 当前状态下允许的命令（design §4.6 转换表）。前端据此决定按钮是否可点 ——
    #: 外部合入后工单已是「已完成」，这里就不再有 merge。
    allowed_commands: list[str] = field(default_factory=list)

    def to_payload(self) -> dict[str, Any]:
        """detail = summary + 补充字段；**缺省字段一律省略，不返回 null**（design §3.1.1）。"""
        payload = self.summary.to_payload()
        optional = {
            "status_reason": self.status_reason,
            "tapd_status_raw": self.tapd_status_raw,
            "triage_gaps": self.triage_gaps,
            "triage_failure_kind": self.triage_failure_kind,
            "affected_version": self.affected_version,
            "reproduce_condition": self.reproduce_condition,
            "expected_behavior": self.expected_behavior,
            "target_branch": self.target_branch,
            "target_repo": self.target_repo,
            "merged_pr_id": str(self.merged_pr_id) if self.merged_pr_id else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
        payload["triage_state"] = self.triage_state
        payload["external_closed"] = self.external_closed
        payload["external_merged"] = self.external_merged
        payload["allowed_commands"] = list(self.allowed_commands)
        for key, value in optional.items():
            if value is not None:
                payload[key] = value
        return payload


@dataclass(frozen=True)
class TicketEventRecord:
    """一条领域事件（design §3.4.1 的信封）。"""

    event_id: uuid.UUID
    type: str
    version: int
    occurred_at: datetime
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any]
    trace_id: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "event_id": str(self.event_id),
            "type": self.type,
            "version": self.version,
            "occurred_at": self.occurred_at.isoformat(),
            "aggregate": {"type": self.aggregate_type, "id": self.aggregate_id},
            "payload": self.payload,
            "trace_id": self.trace_id,
        }


@dataclass(frozen=True)
class TicketRoundRecord:
    """一轮的摘要。"""

    id: uuid.UUID
    ticket_id: uuid.UUID
    round_no: int
    state: str
    base_commit: str | None
    head_commit: str | None
    branch: str | None
    pr_id: uuid.UUID | None
    task_id: uuid.UUID | None
    started_at: datetime | None
    ended_at: datetime | None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": str(self.id),
            "ticket_id": str(self.ticket_id),
            "round_no": self.round_no,
            "state": self.state,
        }
        for key, value in (
            ("base_commit", self.base_commit),
            ("head_commit", self.head_commit),
            ("branch", self.branch),
            ("pr_id", str(self.pr_id) if self.pr_id else None),
            ("task_id", str(self.task_id) if self.task_id else None),
            ("started_at", self.started_at.isoformat() if self.started_at else None),
            ("ended_at", self.ended_at.isoformat() if self.ended_at else None),
        ):
            if value is not None:
                payload[key] = value
        return payload


# ---------------------------------------------------------------------------
# 列表
# ---------------------------------------------------------------------------
async def list_tickets(
    session: AsyncSession,
    principal: PrincipalContext,
    query: TicketListQuery,
) -> Page[TicketSummaryRecord]:
    """列出当前主体可见的工单。"""
    if query.tab not in TAB_STATUSES:
        raise InvalidQueryError(f"未知页签 {query.tab}")
    if query.owner not in OWNERS:
        raise InvalidQueryError(f"未知 owner 取值 {query.owner}")

    stmt = _visible_tickets(principal, query.owner)
    stmt = _apply_filters(stmt, query)

    rows = (
        await session.execute(
            stmt.order_by(Ticket.updated_at.desc(), Ticket.id.desc()).limit(query.limit + 1)
        )
    ).all()
    has_more = len(rows) > query.limit
    page_rows = rows[: query.limit]

    items = [_to_summary(row) for row in page_rows]
    next_cursor = None
    if has_more and page_rows:
        last = page_rows[-1]
        next_cursor = Cursor(updated_at=last.updated_at, id=last.id).encode()
    return Page(items=items, next_cursor=next_cursor, has_more=has_more)


def _visible_tickets(principal: PrincipalContext, owner: str) -> Select[Any]:
    """可见性条件 —— **写在 SQL 里**，不在应用层后置过滤。"""
    if not principal.active:
        # 离职/停用账号看不到任何工单（EDGE-17：权限实时重算）
        return cast("Select[Any]", select(*SUMMARY_COLUMNS).where(Ticket.id.is_(None)))
    as_owner = or_(
        Ticket.owner_principal_id == principal.id,
        Ticket.deputy_principal_id == principal.id,
    )
    as_module_owner = Ticket.module_owner_principal_id == principal.id
    if owner == OWNER_ME:
        return cast("Select[Any]", select(*SUMMARY_COLUMNS).where(as_owner))
    if owner == OWNER_MODULE:
        return cast("Select[Any]", select(*SUMMARY_COLUMNS).where(as_module_owner))
    return cast("Select[Any]", select(*SUMMARY_COLUMNS).where(or_(as_owner, as_module_owner)))


def _apply_filters(stmt: Select[Any], query: TicketListQuery) -> Select[Any]:
    statuses = TAB_STATUSES[query.tab]
    if statuses:
        stmt = stmt.where(Ticket.status.in_(statuses))
    if query.module:
        stmt = stmt.where(Ticket.module == query.module)
    if query.keyword:
        pattern = f"%{query.keyword}%"
        stmt = stmt.where(
            or_(Ticket.ticket_no.ilike(pattern), Ticket.title.ilike(pattern)),
        )
    if query.cursor is not None:
        # keyset 分页：严格小于上一页最后一条的排序键
        stmt = stmt.where(
            or_(
                Ticket.updated_at < query.cursor.updated_at,
                and_(
                    Ticket.updated_at == query.cursor.updated_at,
                    Ticket.id < query.cursor.id,
                ),
            )
        )
    return stmt


def _to_summary(row: Any) -> TicketSummaryRecord:
    return TicketSummaryRecord(
        id=row.id,
        ticket_no=row.ticket_no,
        title=row.title,
        module=row.module,
        status=row.status,
        current_round=row.current_round,
        version=row.version,
        owner_principal_id=row.owner_principal_id,
        updated_at=row.updated_at,
    )


# ---------------------------------------------------------------------------
# 详情 / 事件流 / 轮次 / 初筛
# ---------------------------------------------------------------------------
async def get_ticket_detail(
    session: AsyncSession,
    ticket_id: uuid.UUID,
) -> TicketDetailRecord | None:
    """工单详情。**调用方必须先做可见性判定**（守卫统一返回 404）。"""
    row = (
        await session.execute(
            select(
                Ticket.id,
                Ticket.ticket_no,
                Ticket.title,
                Ticket.module,
                Ticket.status,
                Ticket.status_reason,
                Ticket.tapd_status_raw,
                Ticket.current_round,
                Ticket.version,
                Ticket.owner_principal_id,
                Ticket.updated_at,
                Ticket.created_at,
                Ticket.triage_state,
                Ticket.triage_gaps,
                Ticket.triage_failure_kind,
                Ticket.affected_version,
                Ticket.reproduce_condition,
                Ticket.expected_behavior,
                Ticket.target_branch,
                Ticket.target_repo,
                Ticket.external_closed,
                Ticket.external_merged,
                Ticket.merged_pr_id,
            ).where(Ticket.id == ticket_id)
        )
    ).one_or_none()
    if row is None:
        return None
    summary = TicketSummaryRecord(
        id=row.id,
        ticket_no=row.ticket_no,
        title=row.title,
        module=row.module,
        status=row.status,
        current_round=row.current_round,
        version=row.version,
        owner_principal_id=row.owner_principal_id,
        updated_at=row.updated_at,
    )
    return TicketDetailRecord(
        summary=summary,
        status_reason=row.status_reason,
        tapd_status_raw=row.tapd_status_raw,
        triage_state=row.triage_state,
        triage_gaps=list(row.triage_gaps or []),
        triage_failure_kind=row.triage_failure_kind,
        affected_version=row.affected_version,
        reproduce_condition=row.reproduce_condition,
        expected_behavior=row.expected_behavior,
        target_branch=row.target_branch,
        target_repo=row.target_repo,
        external_closed=row.external_closed,
        external_merged=row.external_merged,
        allowed_commands=list(legal_commands(row.status)),
        merged_pr_id=row.merged_pr_id,
        created_at=row.created_at,
    )


async def list_ticket_events(
    session: AsyncSession,
    ticket_id: uuid.UUID,
) -> list[TicketEventRecord]:
    """工单的事件流，按发生时间**正序**（design §3.3）。"""
    rows = (
        await session.execute(
            select(
                OutboxEvent.event_id,
                OutboxEvent.type,
                OutboxEvent.version,
                OutboxEvent.created_at,
                OutboxEvent.aggregate_type,
                OutboxEvent.aggregate_id,
                OutboxEvent.payload,
                OutboxEvent.trace_id,
            )
            .where(OutboxEvent.aggregate_id == str(ticket_id))
            .order_by(OutboxEvent.created_at, OutboxEvent.id)
        )
    ).all()
    return [
        TicketEventRecord(
            event_id=row.event_id,
            type=row.type,
            version=row.version,
            occurred_at=row.created_at,
            aggregate_type=row.aggregate_type,
            aggregate_id=row.aggregate_id,
            payload=row.payload or {},
            trace_id=row.trace_id,
        )
        for row in rows
    ]


async def list_ticket_rounds(
    session: AsyncSession,
    ticket_id: uuid.UUID,
) -> list[TicketRoundRecord]:
    """工单的轮次列表（AC-05）。"""
    rows = (
        await session.execute(
            select(
                TicketRound.id,
                TicketRound.ticket_id,
                TicketRound.round_no,
                TicketRound.state,
                TicketRound.base_commit,
                TicketRound.head_commit,
                TicketRound.branch,
                TicketRound.pr_id,
                TicketRound.task_id,
                TicketRound.started_at,
                TicketRound.ended_at,
            )
            .where(TicketRound.ticket_id == ticket_id)
            .order_by(TicketRound.round_no)
        )
    ).all()
    return [
        TicketRoundRecord(
            id=row.id,
            ticket_id=row.ticket_id,
            round_no=row.round_no,
            state=row.state,
            base_commit=row.base_commit,
            head_commit=row.head_commit,
            branch=row.branch,
            pr_id=row.pr_id,
            task_id=row.task_id,
            started_at=row.started_at,
            ended_at=row.ended_at,
        )
        for row in rows
    ]


async def get_ticket_triage(
    session: AsyncSession,
    ticket_id: uuid.UUID,
) -> dict[str, Any] | None:
    """初筛结论与缺口清单（design §3.3）。"""
    row = (
        await session.execute(
            select(
                Ticket.triage_state,
                Ticket.triage_gaps,
                Ticket.triage_failure_kind,
                Ticket.affected_version,
                Ticket.reproduce_condition,
                Ticket.expected_behavior,
                Ticket.target_branch,
            ).where(Ticket.id == ticket_id)
        )
    ).one_or_none()
    if row is None:
        return None
    payload: dict[str, Any] = {
        "ticket_id": str(ticket_id),
        "triage_state": row.triage_state,
        "gaps": list(row.triage_gaps or []),
    }
    for key, value in (
        ("triage_failure_kind", row.triage_failure_kind),
        ("affected_version", row.affected_version),
        ("reproduce_condition", row.reproduce_condition),
        ("expected_behavior", row.expected_behavior),
        ("target_branch", row.target_branch),
    ):
        if value is not None:
            payload[key] = value
    return payload
