"""工单命令集（design §3.2，INV-1 / INV-2 / D12）。

**这是工单状态唯一的对外写入口。** 客户端只能发 5 个**命名命令**，请求体里
**没有** ``target_status`` —— 目标状态由服务端按转换表决定（design §2.3.1b、
EDGE-26）。出现 ``target_status`` 即 ``400 INVALID_COMMAND``。

四条边界：

1. **封闭命令集**：不在 :data:`COMMAND_SPECS` 里的命令一律 400，不做「猜」。
2. **角色先于状态**：先判发起人（负责人 / 模块 owner / 具备开工权），再判前置
   状态。反过来会让无权的人探测到这张单现在处于什么状态。
3. **状态由转换表决定**：命令 → 目标状态的映射只在
   :mod:`forgepilot.domain.tickets.transitions` 里，本模块不复制一份。
4. **前置校验失败不产生副作用**：校验全在状态机写入之前，失败即抛错，
   工单、轮次、任务都不动。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Opinion, Pr, Ticket
from forgepilot.domain.authz.capabilities import (
    CAN_MERGE,
    CAN_START_REPAIR,
    CapabilityEvaluator,
    PrincipalContext,
)
from forgepilot.domain.delivery.merge_gate import (
    HELD_OPINION_STATUSES,
    evaluate_merge_gate,
    has_active_task,
    is_ticket_owner,
    raise_for_decision,
)
from forgepilot.domain.delivery.pr import PR_MERGED
from forgepilot.domain.errors import (
    ForbiddenNotOwnerError,
    InvalidCommandError,
    MergeGateError,
    ReviewOpinionRequiredError,
    TaskAlreadyRunningError,
    TicketNotFoundError,
    TicketStateInvalidError,
)
from forgepilot.domain.tickets.state_machine import TicketStateMachine
from forgepilot.domain.tickets.transitions import (
    COMMAND_SPECS,
    MERGE,
    RE_TRIAGE,
    REQUEST_CHANGES,
    START_REPAIR,
    SUBMIT_MISSING_INFO,
    allowed_commands,
    lookup,
)

#: 允许的执行环境（design §3.2.2 的 ``start_repair`` params）
ENV_TYPES = ("vm", "local")


@dataclass(frozen=True)
class CommandRequest:
    """一条命令请求。"""

    ticket_id: uuid.UUID
    command: str
    params: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CommandAccepted:
    """命令被受理的结果（design §3.2.1 的响应体）。"""

    command_id: uuid.UUID
    ticket_id: uuid.UUID
    command: str
    resulting_status: str
    round_no: int

    def to_payload(self) -> dict[str, Any]:
        return {
            "command_id": str(self.command_id),
            "ticket_id": str(self.ticket_id),
            "command": self.command,
            "accepted": True,
            "resulting_status": self.resulting_status,
            "round": self.round_no,
        }


class CommandService:
    """命令集执行器。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._state_machine = TicketStateMachine(session)
        self._capabilities = CapabilityEvaluator(session)

    async def submit(
        self,
        request: CommandRequest,
        principal: PrincipalContext,
    ) -> CommandAccepted:
        """受理一条命令。

        失败一律抛领域异常，**不产生任何状态变更**。
        """
        command = request.command
        if command not in COMMAND_SPECS:
            raise InvalidCommandError(
                f"未知命令 {command}",
                details={"command": command, "allowed_commands": list(COMMAND_SPECS)},
            )
        if "target_status" in request.params:
            # EDGE-26 / D12：客户端不得指定目标状态
            raise InvalidCommandError(
                "请求体不得包含 target_status",
                details={"command": command, "field": "target_status"},
            )

        await self._authorize(command, request.ticket_id, principal)
        await self._assert_state_allows(request.ticket_id, command)
        await self._check_preconditions(command, request, principal)

        outcome = await self._state_machine.execute(
            ticket_id=request.ticket_id,
            command=command,
            params=dict(request.params),
        )
        return CommandAccepted(
            command_id=uuid.uuid4(),
            ticket_id=request.ticket_id,
            command=command,
            resulting_status=outcome.to_status,
            round_no=outcome.round_no,
        )

    # -- 角色 ---------------------------------------------------------------
    async def _authorize(
        self,
        command: str,
        ticket_id: uuid.UUID,
        principal: PrincipalContext,
    ) -> None:
        """判发起人。

        - ``start_repair``：负责人 **且** 具备 ``can_start_repair``（在权限组内）
        - ``submit_missing_info`` / ``re_triage``：**负责人**（代理人不算 —— 代理
          只在合入 / 返修时代表 owner）
        - ``request_changes`` / ``merge``：该单所属模块的 owner（或代理 owner）
        """
        await self._ensure_exists(ticket_id)

        # 在职判定（EDGE-17）：离职 / 停用账号对**全部**资源一律无权。
        # 这一条必须排在最前面 —— 负责人身份判定只比 ID，不看账号状态，
        # 离职的负责人会绕过能力判定拿到 can_merge 之外的两条命令。
        if not principal.active:
            raise ForbiddenNotOwnerError(
                "账号已离职或被停用",
                details={
                    "ticket_id": str(ticket_id),
                    "action": "can_manage",
                    "command": command,
                },
            )

        if command == START_REPAIR:
            decision = await self._capabilities.check(
                principal=principal,
                resource_type="ticket",
                resource_id=ticket_id,
                action=CAN_START_REPAIR,
            )
            if not decision.allowed:
                raise ForbiddenNotOwnerError(
                    decision.reason,
                    details={
                        "ticket_id": str(ticket_id),
                        "action": CAN_START_REPAIR,
                        "command": command,
                    },
                )
            return

        if command in (SUBMIT_MISSING_INFO, RE_TRIAGE):
            if not await is_ticket_owner(self._session, ticket_id, principal.id):
                raise ForbiddenNotOwnerError(
                    "不是该单负责人",
                    details={
                        "ticket_id": str(ticket_id),
                        "action": "can_manage",
                        "command": command,
                    },
                )
            return

        decision = await self._capabilities.check(
            principal=principal,
            resource_type="ticket",
            resource_id=ticket_id,
            action=CAN_MERGE,
        )
        if not decision.allowed:
            raise ForbiddenNotOwnerError(
                decision.reason,
                details={
                    "ticket_id": str(ticket_id),
                    "action": CAN_MERGE,
                    "command": command,
                },
            )

    async def _ensure_exists(self, ticket_id: uuid.UUID) -> None:
        """工单不存在 → 404。**先于角色判定** —— 不泄露「这张单存在但你无权」。"""
        row = (await self._session.execute(select(Ticket.id).where(Ticket.id == ticket_id))).first()
        if row is None:
            raise TicketNotFoundError(
                f"工单 {ticket_id} 不存在", details={"ticket_id": str(ticket_id)}
            )

    async def _assert_state_allows(self, ticket_id: uuid.UUID, command: str) -> None:
        """前置状态不满足 → 409 ``TICKET_STATE_INVALID``。

        这一步**先于**命令特有的前置校验：在错误的状态下先报「你还没留下评审
        意见」会让人误以为卡在意见上，而真正的原因是状态不对。
        """
        row = (
            await self._session.execute(select(Ticket.status).where(Ticket.id == ticket_id))
        ).first()
        if row is None:
            raise TicketNotFoundError(
                f"工单 {ticket_id} 不存在", details={"ticket_id": str(ticket_id)}
            )
        current_status = row[0]
        transition = lookup(current_status, command)
        if transition is None or not transition.is_legal:
            raise TicketStateInvalidError(
                f"当前状态「{current_status}」不接受命令 {command}",
                details={
                    "current_status": current_status,
                    "command": command,
                    "allowed_commands": list(allowed_commands(current_status)),
                },
            )

    # -- 前置条件 -----------------------------------------------------------
    async def _check_preconditions(
        self,
        command: str,
        request: CommandRequest,
        principal: PrincipalContext,
    ) -> None:
        """命令特有的前置校验。失败时不产生任何副作用。"""
        if command == START_REPAIR:
            env = request.params.get("env")
            if env is not None and str(env) not in ENV_TYPES:
                raise InvalidCommandError(
                    f"未知执行环境 {env}",
                    details={"env": str(env), "allowed_envs": list(ENV_TYPES)},
                )
            if await has_active_task(self._session, request.ticket_id):
                raise TaskAlreadyRunningError(
                    "该单已有在途任务",
                    details={"ticket_id": str(request.ticket_id)},
                )
            return

        if command == REQUEST_CHANGES:
            # EDGE-15：已合入的 PR 不可返修 —— 先判这个，再判「有没有意见」，
            # 否则报出来的是 422「返修前必须先有意见」，把人引向错的原因。
            if await self._has_merged_pr(request.ticket_id):
                raise MergeGateError(
                    "PR_NOT_MERGEABLE",
                    "已合入的 PR 不可返修",
                    details={"ticket_id": str(request.ticket_id)},
                    http_status=409,
                )
            if not await self._has_held_opinion(request.ticket_id):
                raise ReviewOpinionRequiredError(
                    "返修前必须先留下评审意见",
                    details={"ticket_id": str(request.ticket_id)},
                )
            return

        if command == MERGE:
            decision = await evaluate_merge_gate(self._session, ticket_id=request.ticket_id)
            raise_for_decision(decision)

    async def _has_merged_pr(self, ticket_id: uuid.UUID) -> bool:
        """这张单有没有已合入的 PR（EDGE-15）。"""
        row = (
            await self._session.execute(
                select(Pr.id).where(Pr.ticket_id == ticket_id, Pr.state == PR_MERGED).limit(1)
            )
        ).first()
        return row is not None

    async def _has_held_opinion(self, ticket_id: uuid.UUID) -> bool:
        """这张单上是否有可返修的意见（草稿或待下一轮）。"""
        row = (
            await self._session.execute(
                select(Opinion.id)
                .where(Opinion.ticket_id == ticket_id, Opinion.status.in_(HELD_OPINION_STATUSES))
                .limit(1)
            )
        ).first()
        return row is not None


__all__ = [
    "ENV_TYPES",
    "CommandAccepted",
    "CommandRequest",
    "CommandService",
]
