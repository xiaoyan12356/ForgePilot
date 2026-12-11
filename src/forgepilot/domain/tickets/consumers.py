"""工单状态机的事件消费端（design §1.4.1 M2）。

M2 是 ``tickets.status`` 的**唯一写入口**，因此领域事件驱动的状态流转也必须走它：

``ticket.triaged`` 事件到达 → M2 按 design §2.3.1 的状态图把工单推进到
「待修复·已就绪 / 待修复·待补充 / 失败」。

这三条边既不是 5 个封闭命令，也不是 TAPD 状态映射 —— 只在状态图里。
没有这一段，「同步 → 初筛 → 状态流转」这条链在初筛之后就断了。
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.common.event_bus import Event
from forgepilot.common.observability.logging import log_event
from forgepilot.domain.errors import TicketStateInvalidError
from forgepilot.domain.tickets.state_machine import TicketStateMachine
from forgepilot.domain.tickets.transitions import (
    FAILED,
    NEED_INFO,
    READY,
)

logger = logging.getLogger(__name__)

#: 初筛结论的事件类型（design §3.4.2）
TRIAGED_EVENT = "ticket.triaged"

#: 消费者名 —— 去重键的一部分
CONSUMER_NAME = "m2.ticket_state"


def target_status_for(payload: dict[str, object]) -> str:
    """由初筛结论推出目标状态。

    三种结论对应 design §2.3.1 的三条边：

    - 模型坏数据（``failure_kind == "system"``）→ **失败**（系统原因，不是工单缺信息）
    - 四要素齐全（``ready``）→ **待修复·已就绪**
    - 信息不足 → **待修复·待补充**
    """
    if payload.get("failure_kind") == "system":
        return FAILED
    if payload.get("ready"):
        return READY
    return NEED_INFO


def reason_for(payload: dict[str, object], target_status: str) -> str:
    """状态变更原因（写进 ``status_reason``，供人看）。"""
    if target_status == FAILED:
        return f"初筛失败（{payload.get('failure_reason') or '模型输出不可用'}）"
    if target_status == READY:
        return "初筛通过：四要素齐全，可开工"
    gaps = payload.get("gaps")
    count = len(gaps) if isinstance(gaps, list) else 0
    return f"初筛判定信息不足：缺 {count} 项"


async def handle_ticket_triaged(event: Event, session: AsyncSession) -> None:
    """``ticket.triaged`` → 工单状态流转。"""
    payload = event.payload
    raw_id = payload.get("ticket_id")
    if not raw_id:
        log_event(
            logger,
            "ticket.triaged.missing_ticket_id",
            level=logging.WARNING,
            error_code="TRIAGE_EVENT_INVALID",
        )
        return

    target = target_status_for(payload)
    machine = TicketStateMachine(session)
    try:
        outcome = await machine.apply_event_status(
            ticket_id=uuid.UUID(str(raw_id)),
            target_status=target,
            reason=reason_for(payload, target),
        )
    except TicketStateInvalidError as exc:
        # 工单已经走到别的状态去了 —— 先落库者胜出（EDGE-24），不改本地状态
        log_event(
            logger,
            "ticket.triaged.conflict",
            level=logging.WARNING,
            error_code=exc.error_code,
            ticket_no=str(raw_id),
        )
        return

    if outcome.event_ids:
        log_event(
            logger,
            "ticket.triaged.applied",
            level=logging.INFO,
            ticket_no=str(raw_id),
        )
