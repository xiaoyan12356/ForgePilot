"""合入闸门（design §3.2.3，AC-11）。

**校验顺序固定**，任一不通过即拒绝：

1. 发起人是该单所属模块 owner（或代理 owner）？ 否 → 403 ``FORBIDDEN_NOT_OWNER``
2. 存在暂存意见（``DRAFT`` / ``PENDING_NEXT_ROUND``）？ 是 → 422 ``PENDING_REVIEW_OPINIONS``
3. ``verification_result.overall == PASS``？ 否 → 422 ``VERIFICATION_NOT_PASSED``
4. PR 存在（未合入、未关闭）且未在外部合入？ 否 → 409 ``PR_NOT_MERGEABLE``
5. 合入子状态机允许进入「合并中」？ 否 → 409 ``PR_NOT_MERGEABLE``

顺序**不能改**：owner 校验排在意见与验证结论之前 —— 否则非 owner 能通过
「你的意见还没处理」这种信息探测这张单的评审状态。

X4 红线：合入**只能由人发起**。本模块只做校验，不发起合入；代码里不存在
任何无用户请求上下文的 merge 调用路径。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Pr, Task, Ticket, VerificationResult
from forgepilot.domain.delivery.merge_state import MERGEABLE_MERGE_STATES
from forgepilot.domain.delivery.pr import DELIVERABLE_STATES as PR_DELIVERABLE_STATES
from forgepilot.domain.errors import MergeGateError
from forgepilot.domain.review.opinions import STATUS_DRAFT, STATUS_PENDING_NEXT_ROUND

#: 暂存意见的状态口径（AC-11①）：草稿与待下一轮的意见都算「还没处理」
HELD_OPINION_STATUSES = (STATUS_DRAFT, STATUS_PENDING_NEXT_ROUND)

#: 合入子状态机允许进入「合并中」的起始状态（design §3.2.3 第 5 条）——
#: 从 :mod:`forgepilot.domain.delivery.merge_state` 导入，与执行器共用同一份口径：
#: 「合并失败」也在其中（失败可重试，且它**不**触发「禁止重复合入」）。

#: PR 必须处于的状态（design §3.2.3 第 4 条）。
#: 与「交付物」口径**同源** —— 已合入 / 已关闭的 PR 不参与合入决策（EDGE-22）。
DELIVERABLE_STATES = PR_DELIVERABLE_STATES

#: 在途任务的状态（EDGE-08 工单级互斥）
ACTIVE_TASK_STATUSES = ("排队中", "准备环境", "执行中", "验证中")


@dataclass(frozen=True)
class GateDecision:
    """闸门判定结果。"""

    allowed: bool
    reason: str = ""
    code: str = ""
    details: dict[str, Any] | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "code": self.code,
            "details": self.details or {},
        }


async def evaluate_merge_gate(
    session: AsyncSession,
    *,
    ticket_id: uuid.UUID,
) -> GateDecision:
    """跑一遍闸门校验（第 2~5 条；第 1 条 owner 校验由能力判定负责）。"""
    held = await _held_opinion_count(session, ticket_id)
    if held:
        return GateDecision(
            allowed=False,
            reason=f"还有 {held} 条评审意见没处理",
            code="PENDING_REVIEW_OPINIONS",
            details={"ticket_id": str(ticket_id), "held_opinions": held},
        )

    verification = await _latest_verification(session, ticket_id)
    if verification is None:
        return GateDecision(
            allowed=False,
            reason="没有验证结论，不能合入",
            code="VERIFICATION_NOT_PASSED",
            details={"ticket_id": str(ticket_id), "overall": None},
        )
    if verification != "PASS":
        return GateDecision(
            allowed=False,
            reason=f"验证结论是 {verification}，不是 PASS",
            code="VERIFICATION_NOT_PASSED",
            details={"ticket_id": str(ticket_id), "overall": verification},
        )

    pr = await _deliverable_pr(session, ticket_id)
    if pr is None:
        return GateDecision(
            allowed=False,
            reason="这张单没有可合入的 PR",
            code="PR_NOT_MERGEABLE",
            details={"ticket_id": str(ticket_id)},
        )
    if pr["external_merge"]:
        return GateDecision(
            allowed=False,
            reason="PR 已在外部合入",
            code="PR_NOT_MERGEABLE",
            details={"ticket_id": str(ticket_id), "external_merge": True},
        )
    if pr["merge_state"] not in MERGEABLE_MERGE_STATES:
        return GateDecision(
            allowed=False,
            reason=f"合入子状态机当前是 {pr['merge_state']}，不允许进入合并中",
            code="PR_NOT_MERGEABLE",
            details={"ticket_id": str(ticket_id), "merge_state": pr["merge_state"]},
        )

    return GateDecision(allowed=True)


def raise_for_decision(decision: GateDecision) -> None:
    """闸门不通过就抛错（错误码由判定给出）。"""
    if decision.allowed:
        return
    if decision.code in ("PENDING_REVIEW_OPINIONS", "VERIFICATION_NOT_PASSED"):
        http_status = 422
    else:
        http_status = 409
    raise MergeGateError(
        decision.code,
        decision.reason,
        details=decision.details,
        http_status=http_status,
    )


async def has_active_task(session: AsyncSession, ticket_id: uuid.UUID) -> bool:
    """该单是否已有在途任务（EDGE-08 工单级互斥）。"""
    row = (
        await session.execute(
            select(Task.id)
            .where(Task.ticket_id == ticket_id, Task.status.in_(ACTIVE_TASK_STATUSES))
            .limit(1)
        )
    ).first()
    return row is not None


async def _held_opinion_count(session: AsyncSession, ticket_id: uuid.UUID) -> int:
    from sqlalchemy import func

    from forgepilot.adapters.db.models import Opinion

    return (
        await session.execute(
            select(func.count())
            .select_from(Opinion)
            .where(Opinion.ticket_id == ticket_id, Opinion.status.in_(HELD_OPINION_STATUSES))
        )
    ).scalar_one()


async def _latest_verification(session: AsyncSession, ticket_id: uuid.UUID) -> str | None:
    """最新一轮的验证结论。"""
    row = (
        await session.execute(
            select(VerificationResult.overall)
            .where(VerificationResult.ticket_id == ticket_id)
            .order_by(VerificationResult.round_no.desc())
            .limit(1)
        )
    ).first()
    return None if row is None else row[0]


async def _deliverable_pr(session: AsyncSession, ticket_id: uuid.UUID) -> dict[str, Any] | None:
    """当前未合入的 PR —— 也就是「交付物」。

    与 :func:`forgepilot.domain.delivery.pr.current_deliverable` 同一个口径：
    历史 PR（已合入 / 已关闭）归档保留，但**不参与合入决策**（EDGE-22）。
    """
    row = (
        await session.execute(
            select(Pr.state, Pr.merge_state, Pr.external_merge, Pr.pr_no)
            .where(Pr.ticket_id == ticket_id, Pr.state.in_(DELIVERABLE_STATES))
            .order_by(Pr.round_no.desc().nullslast(), Pr.created_at.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return {
        "state": row.state,
        "merge_state": row.merge_state,
        "external_merge": row.external_merge,
        "pr_no": row.pr_no,
    }


async def is_ticket_owner(
    session: AsyncSession,
    ticket_id: uuid.UUID,
    principal_id: uuid.UUID,
) -> bool:
    """是否是该单的**负责人**（不含代理人）。

    代理人（A10）只在合入 / 返修时代表 owner，**不因此获得补信息、重筛的权限**。
    """
    row = (
        await session.execute(select(Ticket.owner_principal_id).where(Ticket.id == ticket_id))
    ).first()
    return row is not None and row[0] == principal_id
