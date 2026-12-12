"""合入执行与外部合入回读（design §1.4.3 / §4.2.7，proposal EDGE-12 / EDGE-13 / X4）。

**合入只能由人发起**（X4）：``POST /prs/{id}/merge`` 由前端在用户点「同意合入」时发出。
后台任务（:mod:`forgepilot.workers.merge_sync`）**只回读**平台侧状态，
**绝不发起**合入 —— 它调的是 ``get_pull_request``，不是 ``merge_pull_request``。

**异步受理**（验收标准 7）：受理接口只做闸门校验 + 把 ``merge_state`` 推到「合并中」，
返回**受理凭据**，不在请求里等合入跑完。真正的合入由执行器在后台完成。

**合入失败不置工单为已完成**（EDGE-12）：失败只把 ``merge_state`` 推到「合并失败」并
记录错误，工单状态不动；「合并失败」也**不**触发「禁止重复合入」—— 它与「已合入」
是两件事，可以重试。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Pr
from forgepilot.domain.authz.capabilities import CAN_MERGE, CapabilityEvaluator
from forgepilot.domain.delivery.merge_gate import evaluate_merge_gate, raise_for_decision
from forgepilot.domain.delivery.merge_state import (
    MERGE_EVENT_FAIL,
    MERGE_EVENT_START,
    MERGE_EVENT_SUCCEED,
    MERGE_FAILED,
    MERGE_MERGED,
    MERGE_MERGING,
    MERGE_NOT_STARTED,
    MERGE_TRANSITIONS,
    MERGEABLE_MERGE_STATES,
    MergeStateError,
    next_merge_state,
)
from forgepilot.domain.delivery.pr import DELIVERABLE_STATES, PR_MERGED
from forgepilot.domain.errors import ForbiddenNotOwnerError, PrNotFoundError
from forgepilot.domain.events.publisher import (
    PR_MERGE_FAILED,
    PR_MERGE_REQUESTED,
    EventPublisher,
)
from forgepilot.domain.events.publisher import (
    # 事件类型与 PR 状态同名（``pr.merged`` vs ``merged``）—— 别名区分，
    # 否则发布器那个会覆盖掉 PR 状态常量，外部合入的判定就永远走不到。
    PR_MERGED as PR_MERGED_EVENT,
)
from forgepilot.domain.tickets.state_machine import TicketStateMachine
from forgepilot.domain.tickets.transitions import DONE


@dataclass(frozen=True)
class MergeAccepted:
    """合入受理凭据（异步受理语义的返回体）。"""

    pr_id: uuid.UUID
    ticket_id: uuid.UUID
    merge_state: str
    accepted_by: uuid.UUID
    accepted_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "pr_id": str(self.pr_id),
            "ticket_id": str(self.ticket_id),
            "merge_state": self.merge_state,
            "accepted": True,
            "accepted_by": str(self.accepted_by),
            "accepted_at": self.accepted_at.isoformat(),
        }


@dataclass(frozen=True)
class MergeOutcome:
    """一次合入的结果。"""

    pr_id: uuid.UUID
    ticket_id: uuid.UUID
    merge_state: str
    external: bool
    merged_by: uuid.UUID | None = None
    merged_at: datetime | None = None
    error: dict[str, Any] | None = field(default=None)

    @property
    def succeeded(self) -> bool:
        return self.merge_state == MERGE_MERGED

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "pr_id": str(self.pr_id),
            "ticket_id": str(self.ticket_id),
            "merge_state": self.merge_state,
            "external": self.external,
            "succeeded": self.succeeded,
        }
        if self.merged_by is not None:
            payload["merged_by"] = str(self.merged_by)
        if self.merged_at is not None:
            payload["merged_at"] = self.merged_at.isoformat()
        if self.error is not None:
            payload["error"] = self.error
        return payload


class MergeService:
    """合入受理、执行与外部合入回写。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._events = EventPublisher(session)
        self._state_machine = TicketStateMachine(session)

    async def request_merge(
        self,
        *,
        pr_id: uuid.UUID,
        principal: Any,
    ) -> MergeAccepted:
        """受理一次合入请求（**异步受理**：不等合入跑完）。

        顺序固定：闸门 5 条 → 子状态机推到「合并中」→ 发受理事件。
        """
        pr = await self._load_pr(pr_id)
        await self._check_gate(pr, principal)

        current = pr.merge_state
        new_state = next_merge_state(current, MERGE_EVENT_START)
        await self._set_merge_state(pr.id, new_state)

        accepted_at = datetime.now(UTC)
        await self._events.publish(
            event_type=PR_MERGE_REQUESTED,
            aggregate_type="pr",
            aggregate_id=pr.id,
            payload={
                "pr_id": str(pr.id),
                "ticket_id": str(pr.ticket_id),
                "pr_no": pr.pr_no,
                "repo": pr.repo,
                "branch": pr.branch,
                "merge_state": new_state,
                "accepted_by": str(principal.id),
                "accepted_at": accepted_at.isoformat(),
            },
        )
        return MergeAccepted(
            pr_id=pr.id,
            ticket_id=pr.ticket_id,
            merge_state=new_state,
            accepted_by=principal.id,
            accepted_at=accepted_at,
        )

    async def execute(
        self,
        *,
        pr_id: uuid.UUID,
        git: Any,
        merged_by: uuid.UUID | None = None,
    ) -> MergeOutcome:
        """执行**已受理**的合入。

        失败时：回执标红（``merge_error``）、工单**不**置为已完成、可重试。
        """
        pr = await self._load_pr(pr_id)
        if pr.merge_state != MERGE_MERGING:
            raise MergeStateError(
                f"合入子状态机当前是 {pr.merge_state}，不能执行合入",
                details={"pr_id": str(pr_id), "merge_state": pr.merge_state},
            )

        try:
            await git.merge_pull_request(project=pr.repo, pr_no=pr.pr_no)
        except Exception as exc:  # 平台侧任何失败都算合入失败
            error = {"reason": str(exc), "kind": type(exc).__name__}
            await self._set_merge_state(pr.id, MERGE_FAILED, merge_error=error)
            await self._events.publish(
                event_type=PR_MERGE_FAILED,
                aggregate_type="pr",
                aggregate_id=pr.id,
                payload={
                    "pr_id": str(pr.id),
                    "ticket_id": str(pr.ticket_id),
                    "merge_state": MERGE_FAILED,
                    "external": False,
                    "error": error,
                },
            )
            return MergeOutcome(
                pr_id=pr.id,
                ticket_id=pr.ticket_id,
                merge_state=MERGE_FAILED,
                external=False,
                error=error,
            )

        merged_at = datetime.now(UTC)
        await self._set_merge_state(
            pr.id,
            MERGE_MERGED,
            merged_by=merged_by,
            merged_at=merged_at,
            state=PR_MERGED,
        )
        await self._finish_ticket(pr.ticket_id, reason="合入完成")
        await self._events.publish(
            event_type=PR_MERGED_EVENT,
            aggregate_type="pr",
            aggregate_id=pr.id,
            payload={
                "pr_id": str(pr.id),
                "ticket_id": str(pr.ticket_id),
                "merge_state": MERGE_MERGED,
                "external": False,
                "merged_by": str(merged_by) if merged_by else None,
                "merged_at": merged_at.isoformat(),
            },
        )
        return MergeOutcome(
            pr_id=pr.id,
            ticket_id=pr.ticket_id,
            merge_state=MERGE_MERGED,
            external=False,
            merged_by=merged_by,
            merged_at=merged_at,
        )

    async def sync_external(
        self,
        *,
        pr_id: uuid.UUID,
        state: str,
        merged_by: uuid.UUID | None = None,
        merged_at: datetime | None = None,
    ) -> MergeOutcome:
        """回读平台侧状态（EDGE-13：PR 被人在平台侧直接合入）。

        平台说「已合入」而本地还没合入 → 标记为**外部合入**，并把工单置为已完成。
        本地已经合入过 → 幂等，不重复标记为外部合入。
        """
        pr = await self._load_pr(pr_id)

        if pr.merge_state == MERGE_MERGED:
            # 已经合入过了 —— 回读是幂等的，不要把内部合入改写成外部合入
            return MergeOutcome(
                pr_id=pr.id,
                ticket_id=pr.ticket_id,
                merge_state=pr.merge_state,
                external=pr.external_merge,
                merged_by=pr.merged_by,
                merged_at=pr.merged_at,
            )

        if state != PR_MERGED:
            await self._session.execute(update(Pr).where(Pr.id == pr.id).values(state=state))
            return MergeOutcome(
                pr_id=pr.id,
                ticket_id=pr.ticket_id,
                merge_state=pr.merge_state,
                external=False,
            )

        merged_at = merged_at or datetime.now(UTC)
        await self._set_merge_state(
            pr.id,
            MERGE_MERGED,
            merged_by=merged_by,
            merged_at=merged_at,
            external_merge=True,
            state=PR_MERGED,
        )
        await self._finish_ticket(pr.ticket_id, reason="外部合入")
        await self._events.publish(
            event_type=PR_MERGED_EVENT,
            aggregate_type="pr",
            aggregate_id=pr.id,
            payload={
                "pr_id": str(pr.id),
                "ticket_id": str(pr.ticket_id),
                "merge_state": MERGE_MERGED,
                "external": True,
                "merged_by": str(merged_by) if merged_by else None,
                "merged_at": merged_at.isoformat(),
            },
        )
        return MergeOutcome(
            pr_id=pr.id,
            ticket_id=pr.ticket_id,
            merge_state=MERGE_MERGED,
            external=True,
            merged_by=merged_by,
            merged_at=merged_at,
        )

    # -- 内部 ---------------------------------------------------------------
    async def _load_pr(self, pr_id: uuid.UUID) -> Pr:
        row = (await self._session.execute(select(Pr).where(Pr.id == pr_id))).scalar_one_or_none()
        if row is None:
            raise PrNotFoundError(f"PR {pr_id} 不存在", details={"pr_id": str(pr_id)})
        return row

    async def _check_gate(self, pr: Pr, principal: Any) -> None:
        """闸门 5 条。PR 级接口不走命令服务，owner 判定在这里做。"""
        if pr.state not in DELIVERABLE_STATES:
            raise MergeStateError(
                f"PR 状态是 {pr.state}，不是当前交付物",
                details={"pr_id": str(pr.id), "pr_state": pr.state},
            )
        decision = await CapabilityEvaluator(self._session).check(
            principal=principal,
            resource_type="ticket",
            resource_id=pr.ticket_id,
            action=CAN_MERGE,
        )
        if not decision.allowed:
            raise ForbiddenNotOwnerError(
                decision.reason,
                details={
                    "ticket_id": str(pr.ticket_id),
                    "pr_id": str(pr.id),
                    "action": CAN_MERGE,
                },
            )
        gate = await evaluate_merge_gate(self._session, ticket_id=pr.ticket_id)
        raise_for_decision(gate)

    async def _set_merge_state(
        self,
        pr_id: uuid.UUID,
        merge_state: str,
        *,
        merged_by: uuid.UUID | None = None,
        merged_at: datetime | None = None,
        external_merge: bool | None = None,
        merge_error: dict[str, Any] | None = None,
        state: str | None = None,
    ) -> None:
        values: dict[str, Any] = {"merge_state": merge_state}
        if state is not None:
            values["state"] = state
        if merged_by is not None:
            values["merged_by"] = merged_by
        if merged_at is not None:
            values["merged_at"] = merged_at
        if external_merge is not None:
            values["external_merge"] = external_merge
        if merge_error is not None:
            values["merge_error"] = merge_error
        await self._session.execute(update(Pr).where(Pr.id == pr_id).values(**values))

    async def _finish_ticket(self, ticket_id: uuid.UUID, *, reason: str) -> None:
        """合入成功后把工单置为「已完成」。

        状态写入**只走状态机**（AC-02 唯一写入口）—— 走事件通道的
        「待评审 → 已完成」这条边（design §2.3.1 状态图）。
        """
        await self._state_machine.apply_event_status(
            ticket_id=ticket_id,
            target_status=DONE,
            reason=reason,
        )


__all__ = [
    "MERGEABLE_MERGE_STATES",
    "MERGE_EVENT_FAIL",
    "MERGE_EVENT_START",
    "MERGE_EVENT_SUCCEED",
    "MERGE_FAILED",
    "MERGE_MERGED",
    "MERGE_MERGING",
    "MERGE_NOT_STARTED",
    "MERGE_TRANSITIONS",
    "MergeAccepted",
    "MergeOutcome",
    "MergeService",
    "MergeStateError",
    "next_merge_state",
]
