"""意见消费（design §2.3.3 意见锚点可消费语义 / proposal INV-4 / EDGE-14）。

三条硬约束：

1. **消费不改意见状态** —— 「已收到」≠「已改好」。消费只是把意见读出来注入
   上下文，并发出 ``opinion.consumed`` 事件；``opinions.status`` **保持**
   ``PENDING_NEXT_ROUND``，绝不因「被读到」而变成 ``ADDRESSED``。
2. **锚点按函数上下文注入** —— 行号会漂移，因此注入的是
   ``function_signature`` + ``line_text`` + ``file_path``，行号只作参考。
3. **启发式判定只是建议** —— 消费结束后平台比对 Agent 的 diff 与锚点上下文，
   产出 ``ADDRESSED`` / ``NOT_ADDRESSED`` **建议值**，并用
   ``addressed_by_heuristic = true`` 标记「这是建议不是硬判定」（EDGE-14）。
   建议值**不阻断合入、不改变工单状态**，也**不回写**意见表的状态列 ——
   写回由上层在人工确认后进行。

因此本模块**不 import 领域层的写函数**，只 import 领域层的读函数
（``pending_opinions`` / ``list_opinions``）与事件发布器。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.domain.events.publisher import (
    OPINION_CONSUMED,
    EventPublisher,
)
from forgepilot.domain.review.opinions import (
    ANCHOR_CODE_LINE,
    STATUS_ADDRESSED,
    STATUS_NOT_ADDRESSED,
    OpinionRecord,
    pending_opinions,
)

#: 启发式判定给出的**建议**状态值（与 opinions.status 同名，便于人读）
SUGGESTION_ADDRESSED = STATUS_ADDRESSED
SUGGESTION_NOT_ADDRESSED = STATUS_NOT_ADDRESSED


@dataclass(frozen=True)
class OpinionAnchorView:
    """一条意见的锚点视图（注入上下文用）。

    ``function_signature`` 与 ``line_text`` 是消费时**真正起作用**的两个字段 ——
    行号会漂移，函数签名与原文才是稳定的定位依据（design §2.3.3）。
    """

    file_path: str
    function_signature: str
    line_text: str
    line_no: int | None = None
    base_commit: str | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "file_path": self.file_path,
            "function_signature": self.function_signature,
            "line_text": self.line_text,
        }
        if self.line_no is not None:
            payload["line_no"] = self.line_no
        if self.base_commit:
            payload["base_commit"] = self.base_commit
        return payload


@dataclass(frozen=True)
class ConsumedOpinion:
    """一条被消费的意见。

    ``addressed`` 是**消费那一刻**的判定结果，不是意见的状态：
    它表示「这条意见有没有被锚定到本轮改动的位置」，
    **不表示**意见已被改好 —— 意见状态仍由人工/上层决定。
    """

    opinion_id: uuid.UUID
    body: str
    anchor_type: str
    anchor: OpinionAnchorView | None
    addressed: bool
    #: 判定所依据的启发式依据（命中了哪个函数上下文）
    matched_signature: str | None = None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "opinion_id": str(self.opinion_id),
            "body": self.body,
            "anchor_type": self.anchor_type,
            "addressed": self.addressed,
        }
        if self.anchor is not None:
            payload["anchor"] = self.anchor.to_payload()
        if self.matched_signature is not None:
            payload["matched_signature"] = self.matched_signature
        return payload


@dataclass(frozen=True)
class OpinionConsumption:
    """一次意见消费的结果。"""

    round_no: int
    consumed: tuple[ConsumedOpinion, ...] = ()
    #: 注入上下文的文本（按函数上下文组织）
    context_text: str = ""
    #: 启发式判定给出的建议值 —— **建议**，不是结论
    suggestions: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    event_ids: tuple[uuid.UUID, ...] = field(default_factory=tuple)

    @property
    def addressed_count(self) -> int:
        return sum(1 for item in self.consumed if item.addressed)

    def to_payload(self) -> dict[str, Any]:
        return {
            "round": self.round_no,
            "consumed": [item.to_payload() for item in self.consumed],
            "suggestions": [dict(item) for item in self.suggestions],
            "addressed_count": self.addressed_count,
        }


def build_anchor_view(opinion: OpinionRecord) -> OpinionAnchorView | None:
    """把意见的锚点转成「按函数上下文」的视图。

    非代码行锚点（截图 / 测试报告 / 无锚点）没有函数上下文，返回 None ——
    消费时仍会把正文注入，只是没有代码定位信息。
    """
    if opinion.anchor_type != ANCHOR_CODE_LINE:
        return None
    anchor = opinion.anchor or {}
    file_path = str(anchor.get("file_path") or "")
    function_signature = str(anchor.get("function_signature") or "")
    line_text = str(anchor.get("line_text") or "")
    if not file_path and not function_signature:
        return None
    line_no = anchor.get("line_no")
    base_commit = anchor.get("base_commit")
    return OpinionAnchorView(
        file_path=file_path,
        function_signature=function_signature,
        line_text=line_text,
        line_no=int(line_no) if isinstance(line_no, int) else None,
        base_commit=str(base_commit) if base_commit else None,
    )


def render_opinion_context(consumed: tuple[ConsumedOpinion, ...]) -> str:
    """把消费到的意见拼成给 Agent 看的文本。

    注入的是**函数上下文**（文件路径 + 函数签名 + 原行文本），行号只在
    有值时附带 —— 因为行号会漂移，靠它定位会改错地方。
    """
    if not consumed:
        return ""
    blocks: list[str] = []
    for item in consumed:
        header = f"评审意见（{item.anchor_type}）"
        if item.anchor is not None:
            header += f"：{item.anchor.file_path}"
            if item.anchor.function_signature:
                header += f" · {item.anchor.function_signature}"
        blocks.append(f"{header}\n{item.body}")
        if item.anchor is not None and item.anchor.line_text:
            blocks.append(f"（原行文本：{item.anchor.line_text}）")
    return "\n\n".join(blocks)


class OpinionConsumer:
    """意见消费器。

    依赖**注入**的领域层读函数与事件发布器 —— 宿主侧装配时给什么就用什么，
    这样本模块既不反向依赖领域层实现细节，也能在测试里用替身。
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        publisher: EventPublisher | None = None,
    ) -> None:
        self._session = session
        self._publisher = publisher or EventPublisher(session)

    async def consume(
        self,
        *,
        ticket_id: uuid.UUID,
        round_no: int,
        changed_signatures: tuple[str, ...] = (),
    ) -> OpinionConsumption:
        """拉取待消费意见、注入上下文、发出 ``opinion.consumed`` 事件。

        ``changed_signatures`` 是本轮 Agent 改动**触及到的函数签名集合** ——
        启发式判定用它比对锚点上下文，给出建议值。

        **不改意见状态**：读到的意见状态原样保留（仍是
        ``PENDING_NEXT_ROUND``），只有建议值被产出，且带
        ``addressed_by_heuristic = true``。
        """
        opinions = await pending_opinions(self._session, ticket_id=ticket_id)
        consumed: list[ConsumedOpinion] = []
        suggestions: list[dict[str, Any]] = []
        event_ids: list[uuid.UUID] = []

        for opinion in opinions:
            view = build_anchor_view(opinion)
            addressed, matched = _heuristic_addressed(view, changed_signatures)
            consumed.append(
                ConsumedOpinion(
                    opinion_id=opinion.id,
                    body=opinion.body,
                    anchor_type=opinion.anchor_type,
                    anchor=view,
                    addressed=addressed,
                    matched_signature=matched,
                )
            )
            suggestions.append(
                {
                    "opinion_id": str(opinion.id),
                    "suggested_status": (
                        SUGGESTION_ADDRESSED if addressed else SUGGESTION_NOT_ADDRESSED
                    ),
                    # 关键标记：这是**建议**不是硬判定（EDGE-14）
                    "addressed_by_heuristic": True,
                    "round": round_no,
                    "reason": (
                        f"改动触及了函数 {matched}" if matched else "本轮改动未触及锚点所在的函数"
                    ),
                }
            )
            envelope = await self._publisher.publish(
                event_type=OPINION_CONSUMED,
                aggregate_type="ticket",
                aggregate_id=ticket_id,
                payload={
                    "opinion_id": str(opinion.id),
                    "ticket_id": str(ticket_id),
                    "round": round_no,
                    "addressed": addressed,
                    "addressed_by_heuristic": True,
                },
            )
            event_ids.append(envelope.event_id)

        result = tuple(consumed)
        return OpinionConsumption(
            round_no=round_no,
            consumed=result,
            context_text=render_opinion_context(result),
            suggestions=tuple(suggestions),
            event_ids=tuple(event_ids),
        )


def _heuristic_addressed(
    view: OpinionAnchorView | None,
    changed_signatures: tuple[str, ...],
) -> tuple[bool, str | None]:
    """启发式判定：锚点所在函数是否被本轮改动触及。

    判据是**函数签名**而不是行号 —— 行号会漂移（design §2.3.3）。

    无锚点或无代码上下文的意见**判为未处理**：没有锚点就没有可比对的依据，
    宁可说「不知道」也不要假装改好了。
    """
    if view is None or not view.function_signature:
        return False, None
    for signature in changed_signatures:
        if signature and signature in view.function_signature:
            return True, signature
    return False, None


__all__ = [
    "SUGGESTION_ADDRESSED",
    "SUGGESTION_NOT_ADDRESSED",
    "ConsumedOpinion",
    "OpinionAnchorView",
    "OpinionConsumer",
    "OpinionConsumption",
    "build_anchor_view",
    "render_opinion_context",
]
