"""初筛的事件消费端（design §1.4.1 M3）。

``ticket.synced``（TAPD 同步完成）与「重新初筛」类命令到达时触发一次初筛。

M3 的边界（design §1.2）：

- **只做**抽取四要素 + 判定信息是否齐全，产出缺口清单
- **不发**工单状态：结论以 ``ticket.triaged`` 事件发出，状态由 M2 消费事件后落库
- **不做**分诊到人（X6）、**不代写**工单正文（X12）

去重由事件总线保证（(消费者, event_id) 去重表），因此同一张单被反复同步
不会重复调用模型 —— 「已初筛过」的工单还会被 ``triage_state`` 挡一道。
"""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Ticket
from forgepilot.adapters.pl_ai import PlAi
from forgepilot.common.event_bus import Event
from forgepilot.common.observability.logging import log_event
from forgepilot.orchestration.triage.service import TriageService

logger = logging.getLogger(__name__)

#: 消费者名 —— 去重键的一部分
CONSUMER_NAME = "m3.triage"

#: 触发初筛的事件类型
TICKET_SYNCED_EVENT = "ticket.synced"
COMMAND_RE_TRIAGE_EVENT = "command.re_triage"
COMMAND_SUBMIT_MISSING_INFO_EVENT = "command.submit_missing_info"

#: 本消费端订阅的事件类型
SUBSCRIBED_EVENTS = (
    TICKET_SYNCED_EVENT,
    COMMAND_RE_TRIAGE_EVENT,
    COMMAND_SUBMIT_MISSING_INFO_EVENT,
)


class TriageConsumer:
    """``ticket.synced`` / 重新初筛命令 → 跑一次初筛。"""

    def __init__(self, model: PlAi) -> None:
        self._model = model

    async def __call__(self, event: Event, session: AsyncSession) -> None:
        payload = event.payload
        raw_id = payload.get("ticket_id")
        if not raw_id:
            log_event(
                logger,
                "triage.missing_ticket_id",
                level=logging.WARNING,
                error_code="TRIAGE_EVENT_INVALID",
            )
            return

        ticket_id = uuid.UUID(str(raw_id))
        row = (
            await session.execute(
                select(Ticket.triage_state, Ticket.status).where(Ticket.id == ticket_id)
            )
        ).one_or_none()
        if row is None:
            return
        triage_state, _status = row
        if triage_state != "pending":
            # 已初筛过：工单内容没变就别再烧一次模型
            log_event(
                logger,
                "triage.skipped",
                level=logging.INFO,
                ticket_no=str(ticket_id),
            )
            return

        service = TriageService(session, self._model)
        snapshot = await service.load_snapshot(ticket_id)
        if snapshot is None:
            return

        await service.triage(ticket_id, snapshot)
        log_event(
            logger,
            "triage.completed",
            level=logging.INFO,
            ticket_no=str(ticket_id),
        )
