"""跨会话工单定位（design §1.4.5 对话链路）。

定位回答的是「用户说的是哪一张单」：

- **命中唯一** → 直接用它
- **命中多个** → 回问澄清（"你是指 FP-1046 还是 FP-1043？"）
- **命中零个** → 明确说"没有"，**不编造**（EDGE-21）

候选集来自三处：**当前消息里提到的工单号**、**本会话的上下文工单**、
**用户其它历史会话里提到过的工单**（这就是「跨会话」）。

**可见性由权限判定兜底**：定位到的工单必须是当前用户 `can_view` 的 ——
定位不是绕过权限的后门（EDGE-19）。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Ticket
from forgepilot.domain.authz.capabilities import CAN_VIEW, CapabilityEvaluator, PrincipalContext

#: 工单号的写法（FP-1046 / FP-1043）
TICKET_NO_PATTERN = re.compile(r"FP-[0-9A-Za-z]+")

LocationStatus = Literal["unique", "ambiguous", "none"]


@dataclass(frozen=True)
class TicketRef:
    """定位到的工单。"""

    id: uuid.UUID
    ticket_no: str
    title: str
    status: str

    def to_card(self, *, action: str = "查看进度") -> dict[str, str]:
        """前端可点开的工单卡片（design §3.3 的 cards）。"""
        return {
            "kind": "ticket",
            "id": self.ticket_no,
            "ticket_id": str(self.id),
            "title": self.title,
            "status": self.status,
            "action": action,
        }


@dataclass(frozen=True)
class LocationResult:
    """定位结果。"""

    status: LocationStatus
    tickets: tuple[TicketRef, ...] = ()

    @property
    def unique(self) -> TicketRef | None:
        return self.tickets[0] if self.status == "unique" else None

    def question(self) -> str | None:
        """命中多个时的澄清问句。"""
        if self.status != "ambiguous" or not self.tickets:
            return None
        names = " 还是 ".join(ticket.ticket_no for ticket in self.tickets)
        return f"你是指 {names}？"


class TicketLocator:
    """跨会话工单定位。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def locate(
        self,
        *,
        principal: PrincipalContext,
        message: str,
        context_ticket_ids: Sequence[uuid.UUID] = (),
        history_ticket_ids: Sequence[uuid.UUID] = (),
    ) -> LocationResult:
        """定位用户说的那张单。

        消息里**明确提到**工单号时以它为准；没提时退到会话上下文与历史会话。
        """
        mentioned = await self._ids_by_ticket_no(TICKET_NO_PATTERN.findall(message))
        candidates = mentioned or list(dict.fromkeys([*context_ticket_ids, *history_ticket_ids]))

        visible: list[TicketRef] = []
        evaluator = CapabilityEvaluator(self._session)
        for ticket_id in candidates:
            ref = await self._load(principal=principal, ticket_id=ticket_id, evaluator=evaluator)
            if ref is not None:
                visible.append(ref)

        if not visible:
            return LocationResult(status="none")
        if len(visible) == 1:
            return LocationResult(status="unique", tickets=tuple(visible))
        return LocationResult(status="ambiguous", tickets=tuple(visible))

    async def _ids_by_ticket_no(self, ticket_numbers: Sequence[str]) -> list[uuid.UUID]:
        if not ticket_numbers:
            return []
        rows = (
            await self._session.execute(
                select(Ticket.id).where(Ticket.ticket_no.in_(ticket_numbers))
            )
        ).all()
        return [row[0] for row in rows]

    async def _load(
        self,
        *,
        principal: PrincipalContext,
        ticket_id: uuid.UUID,
        evaluator: CapabilityEvaluator,
    ) -> TicketRef | None:
        """取工单；**不可见就当没有**（定位不绕过权限）。"""
        decision = await evaluator.check(
            principal=principal,
            resource_type="ticket",
            resource_id=ticket_id,
            action=CAN_VIEW,
        )
        if not decision.allowed:
            return None
        row = (
            await self._session.execute(
                select(Ticket.id, Ticket.ticket_no, Ticket.title, Ticket.status).where(
                    Ticket.id == ticket_id
                )
            )
        ).one_or_none()
        if row is None:
            return None
        return TicketRef(id=row[0], ticket_no=row[1], title=row[2], status=row[3])


__all__ = [
    "TICKET_NO_PATTERN",
    "LocationResult",
    "LocationStatus",
    "TicketLocator",
    "TicketRef",
]
