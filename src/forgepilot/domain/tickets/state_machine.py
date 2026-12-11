"""工单状态机的统一执行器 —— 全库**唯一**写 ``tickets.status`` 的位置。

design §4.6：「执行器统一行为：命中 → 执行副作用 + 落状态 + 发
``ticket.status_changed``；未命中 → ``409 TICKET_STATE_INVALID``，并在
``details.allowed_commands`` 中返回当前状态允许的命令」。

三条硬约束：

1. **唯一写入口**（INV-1 / AC-02）：状态只能经本模块改；其它模块发领域事件。
2. **同事务**：「落状态 + 写 outbox_events」要么都成，要么都不成。
3. **乐观锁**：写入带 ``WHERE version = <读到的版本>``；影响行数为 0 即判定并发冲突，
   返回 409，**不静默覆盖**。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import CursorResult, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import OutboxEvent, Ticket, TicketRound
from forgepilot.common.trace import current_trace_id
from forgepilot.domain.errors import (
    InvalidCommandError,
    TicketNotFoundError,
    TicketStateInvalidError,
    TicketVersionConflictError,
)
from forgepilot.domain.tickets.transitions import (
    COMMAND_SPECS,
    EffectKind,
    Transition,
    allowed_commands,
    external_transition_allowed,
    lookup,
)

#: 状态变更事件（design §3.4.2）
STATUS_CHANGED_EVENT = "ticket.status_changed"
#: 命令事件前缀（design §1.3.1 用 ``command.start_repair`` 表示「M2 → M4」）
COMMAND_EVENT_PREFIX = "command."


@dataclass(frozen=True)
class TransitionOutcome:
    """一次成功转换的结果。"""

    ticket_id: uuid.UUID
    command: str
    from_status: str
    to_status: str
    round_no: int
    event_ids: tuple[uuid.UUID, ...]

    def to_payload(self) -> dict[str, Any]:
        return {
            "ticket_id": str(self.ticket_id),
            "command": self.command,
            "from_status": self.from_status,
            "resulting_status": self.to_status,
            "round": self.round_no,
        }


class TicketStateMachine:
    """工单状态机执行器。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def execute(
        self,
        *,
        ticket_id: uuid.UUID,
        command: str,
        params: Mapping[str, Any] | None = None,
    ) -> TransitionOutcome:
        """执行一条命令。

        命令不在封闭命令集内 → ``400 INVALID_COMMAND``；
        命令与当前状态不匹配 → ``409 TICKET_STATE_INVALID``；
        版本冲突 → ``409 TICKET_VERSION_CONFLICT``。
        """
        if command not in COMMAND_SPECS:
            raise InvalidCommandError(
                f"未知命令 {command}",
                details={"command": command, "allowed_commands": list(COMMAND_SPECS)},
            )

        if self._session.in_transaction():
            # 已在事务中（调用方要把多步写入放进同一事务），复用之
            return await self._apply(ticket_id, command, params or {})
        async with self._session.begin():
            return await self._apply(ticket_id, command, params or {})

    # -- 内部 ----------------------------------------------------------------
    async def _apply(
        self,
        ticket_id: uuid.UUID,
        command: str,
        params: Mapping[str, Any],
    ) -> TransitionOutcome:
        row = (
            await self._session.execute(
                select(
                    Ticket.ticket_no,
                    Ticket.status,
                    Ticket.version,
                    Ticket.current_round,
                    Ticket.base_commit,
                ).where(Ticket.id == ticket_id)
            )
        ).one_or_none()
        if row is None:
            raise TicketNotFoundError(
                f"工单 {ticket_id} 不存在", details={"ticket_id": str(ticket_id)}
            )

        transition = lookup(row.status, command)
        if transition is None or not transition.is_legal:
            raise TicketStateInvalidError(
                f"当前状态「{row.status}」不接受命令 {command}",
                details={
                    "current_status": row.status,
                    "command": command,
                    "allowed_commands": list(allowed_commands(row.status)),
                },
            )
        assert transition.to_status is not None  # is_legal 已保证

        opens_round = any(effect.kind is EffectKind.OPEN_ROUND for effect in transition.effects)
        emits_command = any(
            effect.kind is EffectKind.EMIT_COMMAND_EVENT for effect in transition.effects
        )
        next_round = row.current_round + 1 if opens_round else row.current_round

        # 乐观锁写入：版本不匹配则影响行数为 0，直接判冲突
        result = cast(
            "CursorResult[Any]",
            await self._session.execute(
                update(Ticket)
                .where(Ticket.id == ticket_id, Ticket.version == row.version)
                .values(
                    status=transition.to_status,
                    status_reason=transition.reason,
                    current_round=next_round,
                    version=row.version + 1,
                    updated_at=func.now(),
                )
            ),
        )
        if result.rowcount == 0:
            raise TicketVersionConflictError(
                f"工单 {ticket_id} 已被并发修改，请重试",
                details={"ticket_id": str(ticket_id), "expected_version": row.version},
            )

        event_ids: list[uuid.UUID] = []

        if opens_round:
            await self._session.execute(
                insert(TicketRound).values(
                    id=uuid.uuid4(),
                    ticket_id=ticket_id,
                    round_no=next_round,
                    state="running",
                    base_commit=row.base_commit,
                    branch=f"forgepilot/{row.ticket_no}",
                    started_at=datetime.now(UTC),
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                )
            )

        status_event_id = uuid.uuid4()
        await self._session.execute(
            insert(OutboxEvent).values(
                event_id=status_event_id,
                type=STATUS_CHANGED_EVENT,
                version=1,
                aggregate_type="ticket",
                aggregate_id=str(ticket_id),
                payload={
                    "ticket_id": str(ticket_id),
                    "from": row.status,
                    "to": transition.to_status,
                    "reason": transition.reason,
                },
                created_at=datetime.now(UTC),
                attempts=0,
            )
        )
        event_ids.append(status_event_id)

        if emits_command:
            command_event_id = uuid.uuid4()
            await self._session.execute(
                insert(OutboxEvent).values(
                    event_id=command_event_id,
                    type=f"{COMMAND_EVENT_PREFIX}{command}",
                    version=1,
                    aggregate_type="ticket",
                    aggregate_id=str(ticket_id),
                    payload={
                        "ticket_id": str(ticket_id),
                        "command": command,
                        "params": dict(params),
                        "round_no": next_round,
                    },
                    created_at=datetime.now(UTC),
                    attempts=0,
                )
            )
            event_ids.append(command_event_id)

        return TransitionOutcome(
            ticket_id=ticket_id,
            command=command,
            from_status=row.status,
            to_status=transition.to_status,
            round_no=next_round,
            event_ids=tuple(event_ids),
        )

    async def apply_external_status(
        self,
        *,
        ticket_id: uuid.UUID,
        target_status: str,
        reason: str,
        expected_version: int,
    ) -> TransitionOutcome:
        """外部驱动（TAPD 同步）的状态变更。

        合法与否由 :data:`EXTERNAL_TRANSITIONS` 判定（design §2.3.7 的映射表）；
        **不允许**的组合（例如「TAPD 关闭但本地在待评审」）抛
        :class:`TicketStateInvalidError` —— 同步作业据此记冲突，**不自动改本地状态**。

        状态写入仍然只有这一个出口（design AC-02）。
        """
        row = (
            await self._session.execute(
                select(Ticket.status, Ticket.version).where(Ticket.id == ticket_id)
            )
        ).one_or_none()
        if row is None:
            raise TicketNotFoundError(
                f"工单 {ticket_id} 不存在", details={"ticket_id": str(ticket_id)}
            )
        current_status, current_version = row
        if current_version != expected_version:
            raise TicketVersionConflictError(
                f"工单 {ticket_id} 已被并发修改，请重试",
                details={
                    "ticket_id": str(ticket_id),
                    "expected_version": expected_version,
                },
            )
        if not external_transition_allowed(current_status, target_status):
            raise TicketStateInvalidError(
                f"外部状态变更不被允许：{current_status} → {target_status}",
                details={
                    "current_status": current_status,
                    "target_status": target_status,
                    "allowed_commands": list(allowed_commands(current_status)),
                },
            )
        if current_status == target_status:
            return TransitionOutcome(
                ticket_id=ticket_id,
                command="external_sync",
                from_status=current_status,
                to_status=target_status,
                round_no=0,
                event_ids=(),
            )

        result = cast(
            "CursorResult[Any]",
            await self._session.execute(
                update(Ticket)
                .where(Ticket.id == ticket_id, Ticket.version == current_version)
                .values(
                    status=target_status,
                    status_reason=reason,
                    version=current_version + 1,
                    updated_at=func.now(),
                )
            ),
        )
        if result.rowcount == 0:
            raise TicketVersionConflictError(
                f"工单 {ticket_id} 已被并发修改，请重试",
                details={"ticket_id": str(ticket_id), "expected_version": current_version},
            )

        event_id = uuid.uuid4()
        await self._session.execute(
            insert(OutboxEvent).values(
                event_id=event_id,
                type=STATUS_CHANGED_EVENT,
                version=1,
                aggregate_type="ticket",
                aggregate_id=str(ticket_id),
                payload={
                    "ticket_id": str(ticket_id),
                    "from": current_status,
                    "to": target_status,
                    "reason": reason,
                },
                trace_id=current_trace_id(),
                created_at=datetime.now(UTC),
                attempts=0,
            )
        )
        return TransitionOutcome(
            ticket_id=ticket_id,
            command="external_sync",
            from_status=current_status,
            to_status=target_status,
            round_no=0,
            event_ids=(event_id,),
        )


def describe_transition(transition: Transition) -> dict[str, Any]:
    """把一条转换规则转成可读结构（供文档与调试用）。"""
    return {
        "from_status": transition.from_status,
        "command": transition.command,
        "to_status": transition.to_status,
        "legal": transition.is_legal,
        "effects": [effect.kind.value for effect in transition.effects],
        "reason": transition.reason,
    }
