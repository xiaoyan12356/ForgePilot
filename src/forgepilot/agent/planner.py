"""意图与范围确认（design §1.4.5 对话链路 / §3.3 M9 输出契约）。

M9 只做五件事：**定位、确认、委派、跟踪、回灌**（R5）。它**不做**初筛、
不分配执行环境、不改代码。

最要紧的一条：**``pending_confirmation`` 非空时，M9 一律不得自行发起命令** ——
必须等前端回传人的确认（§3.2 命令集）。这是 INV-2 闸门在对话路径上的落地
（R5、AC-16）。所以本模块**只产出意图与建议动作**，从不调用命令集。

模型不可用时**降级为只读**并明确告知，不静默失败 —— 一个分不清「模型挂了」
和「确实没有单」的对话接口，会让人以为系统坏了。
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.agent.locator import TicketLocator
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.tickets.queries import TicketListQuery, list_tickets

#: 只读意图（查询 / 列表）
INTENT_LIST = "list"
#: 写意图（要发起命令，必须先确认）
INTENT_START_REPAIR = "start_repair"

#: 只读意图对应的页签
TAB_ALL = "全部"


@runtime_checkable
class IntentClassifier(Protocol):
    """意图分类（由模型适配器实现）。

    返回形如 ``{"intent": "list" | "start_repair", "ticket_refs": ["FP-1043"]}``。
    """

    async def classify(self, *, message: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class AgentReply:
    """M9 的输出（design §3.3 的输出契约）。"""

    reply: str
    cards: tuple[dict[str, Any], ...] = ()
    pending_confirmation: dict[str, Any] | None = None
    actions: tuple[dict[str, Any], ...] = ()

    def to_payload(self) -> dict[str, Any]:
        return {
            "reply": self.reply,
            "cards": list(self.cards),
            "pending_confirmation": self.pending_confirmation,
            "actions": list(self.actions),
        }


class IntentPlanner:
    """把一句话变成「意图 + 卡片 + 待确认项」。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        classifier: IntentClassifier | None = None,
    ) -> None:
        self._session = session
        self._classifier = classifier
        self._locator = TicketLocator(session)

    async def plan(
        self,
        *,
        principal: PrincipalContext,
        message: str,
        context_ticket_ids: Sequence[uuid.UUID] = (),
        history_ticket_ids: Sequence[uuid.UUID] = (),
    ) -> AgentReply:
        """规划一次回复。**不执行任何命令。**"""
        intent = await self._classify(message)

        if intent is None:
            # 模型不可用 → 降级为只读，并**明确告知**
            return await self._read_only_reply(principal, degraded=True)

        if intent == INTENT_LIST:
            return await self._read_only_reply(principal, degraded=False)

        located = await self._locator.locate(
            principal=principal,
            message=message,
            context_ticket_ids=context_ticket_ids,
            history_ticket_ids=history_ticket_ids,
        )
        if located.status == "none":
            # EDGE-21：明确说没有，**不编造**
            return AgentReply(reply="没有找到对应的工单。")
        if located.status == "ambiguous":
            question = located.question() or "你是指哪一张？"
            return AgentReply(
                reply=question,
                cards=tuple(ticket.to_card() for ticket in located.tickets),
                pending_confirmation={
                    "kind": intent,
                    "candidates": [
                        {"ticket_id": ticket.ticket_no, "title": ticket.title}
                        for ticket in located.tickets
                    ],
                    "need": ["ticket_id"],
                },
            )

        ticket = located.tickets[0]
        return AgentReply(
            reply="确认开工吗？确认后由你在界面上确认执行环境。",
            cards=(ticket.to_card(action="开工"),),
            pending_confirmation={
                "kind": intent,
                "candidates": [{"ticket_id": ticket.ticket_no, "title": ticket.title}],
                "need": ["ticket_id", "env"],
            },
            actions=({"kind": intent, "ticket_id": ticket.ticket_no},),
        )

    async def _classify(self, message: str) -> str | None:
        """分类意图。模型不可用 / 返回不认识的值 → ``None``（降级为只读）。"""
        if self._classifier is None:
            return None
        try:
            raw = await self._classifier.classify(message=message)
        except Exception:
            return None
        intent = raw.get("intent")
        if intent not in (INTENT_LIST, INTENT_START_REPAIR):
            return None
        return str(intent)

    async def _read_only_reply(self, principal: PrincipalContext, *, degraded: bool) -> AgentReply:
        """只读能力：列出当前用户可见的工单。

        走的是**与页面直达同一个查询函数**（``list_tickets``）—— 两条入口
        返回的 ``data`` 集合必须一致（AC-15）。
        """
        page = await list_tickets(
            self._session,
            principal,
            TicketListQuery(tab=TAB_ALL, owner="我"),
        )
        cards = tuple(
            {
                "kind": "ticket",
                "id": item.ticket_no,
                "ticket_id": str(item.id),
                "title": item.title,
                "status": item.status,
                "action": "查看进度",
            }
            for item in page.items
        )
        if degraded:
            reply = "模型暂时不可用，我只能先给你看列表；要开工请在页面上操作。"
        elif not cards:
            reply = "你现在没有处理中的 Bug。"
        else:
            reply = f"你有 {len(cards)} 张单。"
        return AgentReply(reply=reply, cards=cards)


__all__ = [
    "INTENT_LIST",
    "INTENT_START_REPAIR",
    "AgentReply",
    "IntentClassifier",
    "IntentPlanner",
]
