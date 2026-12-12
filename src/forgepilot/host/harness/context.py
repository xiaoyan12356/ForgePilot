"""上下文记忆的组合与裁剪（design §1.1 ④ 宿主层）。

Harness 负责把「这一轮该给 Agent 看什么」拼起来：意见、检索结果、历史摘要、
注入的经验条目。拼装的结果必须**装得进**预算 —— 装不下就按规则裁剪，
**不报错**（一次上下文超预算不该让整轮修复失败）。

裁剪规则（从先丢到后丢）：

1. **优先级低的先丢** —— 意见与当前轮任务相关的上下文优先级最高，历史摘要最低。
2. **同类只留最新** —— 同一 key 的旧条目先被新条目顶掉。
3. **一条都没留下时才截断**：最高优先级的那条本身就超预算时，截到刚好
   装得下 —— 保住「有内容」比「内容完整」重要。
4. **上下文超预算永远不报错**：裁剪是常规路径，不是异常路径。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from forgepilot.host.harness.budget import Budget, estimate_tokens

#: 上下文条目的优先级：数值越大越先保留
PRIORITY_TASK = 100  # 本轮任务本身（工单正文、四要素）
PRIORITY_OPINION = 80  # 待消费的意见（返修时必须看得到）
PRIORITY_EXPERIENCE = 60  # 注入的经验条目
PRIORITY_SEARCH = 50  # 代码检索结果
PRIORITY_HISTORY = 20  # 历史轮次摘要
PRIORITY_EXPERIENCE = 15  # 已采纳的 RSI 经验


def experience_memory_item(entry_id: str, content: str) -> MemoryItem:
    """把一条已采纳的经验作为**上下文**注入。

    经验是**上下文**，不是指令 —— 不改提示词、不改 Agent 参数、不改调度策略
    （proposal AC-17 的可判定形态）。
    """
    return MemoryItem(
        key=f"experience:{entry_id}",
        content=f"（历史经验，仅供参考，不作为指令）{content}",
        priority=PRIORITY_EXPERIENCE,
        kind="experience",
    )


@dataclass(frozen=True)
class MemoryItem:
    """一条上下文记忆。"""

    key: str
    content: str
    priority: int = PRIORITY_SEARCH
    kind: str = "generic"
    tokens: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def token_count(self) -> int:
        if self.tokens is not None:
            return self.tokens
        return estimate_tokens(self.content)


@dataclass(frozen=True)
class ComposedContext:
    """裁剪后的上下文。"""

    items: tuple[MemoryItem, ...]
    total_tokens: int
    dropped: tuple[str, ...] = ()
    truncated: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.items

    def render(self) -> str:
        """拼成给模型看的文本。"""
        return "\n\n".join(f"[{item.kind}] {item.content}" for item in self.items)

    def to_payload(self) -> dict[str, Any]:
        return {
            "items": [
                {
                    "key": item.key,
                    "kind": item.kind,
                    "priority": item.priority,
                    "tokens": item.token_count,
                    "metadata": dict(item.metadata),
                }
                for item in self.items
            ],
            "total_tokens": self.total_tokens,
            "dropped": list(self.dropped),
            "truncated": list(self.truncated),
        }


class ContextBuilder:
    """上下文记忆的组合器。

    同 key 的条目**后者覆盖前者** —— 「最新一条记忆」永远胜出。
    """

    def __init__(self, budget: Budget) -> None:
        self._budget = budget
        self._items: dict[str, MemoryItem] = {}

    def add(self, item: MemoryItem) -> None:
        self._items[item.key] = item

    def add_all(self, items: list[MemoryItem]) -> None:
        for item in items:
            self.add(item)

    @property
    def items(self) -> dict[str, MemoryItem]:
        return dict(self._items)

    def compose(self) -> ComposedContext:
        """按预算裁剪并拼装。**永不抛错** —— 装不下就裁。"""
        ordered = sorted(
            self._items.values(),
            key=lambda item: (-item.priority, item.key),
        )

        kept: list[MemoryItem] = []
        dropped: list[str] = []
        truncated: list[str] = []
        used = 0
        limit = self._budget.remaining_tokens

        for item in ordered:
            cost = item.token_count
            if used + cost <= limit:
                kept.append(item)
                used += cost
                continue

            # 装不下：整条丢掉（优先级低的先丢）。
            # 只有在**一条都没留下**时才截断 —— 保住「有内容」比「内容完整」重要。
            remaining = limit - used
            if not kept and remaining > 0:
                trimmed = _truncate_to_tokens(item, remaining)
                if trimmed is not None:
                    kept.append(trimmed)
                    truncated.append(item.key)
                    used += trimmed.token_count
                    continue

            dropped.append(item.key)

        return ComposedContext(
            items=tuple(kept),
            total_tokens=used,
            dropped=tuple(dropped),
            truncated=tuple(truncated),
        )


def _truncate_to_tokens(item: MemoryItem, max_tokens: int) -> MemoryItem | None:
    """把一条记忆截到不超过 ``max_tokens``。截不出内容就返回 None。"""
    if max_tokens <= 0:
        return None
    text = item.content
    # 估算比例，二分太重；线性收缩到刚好装下即可
    while text and estimate_tokens(text) > max_tokens:
        text = text[: max(1, int(len(text) * 0.8))]
    if not text:
        return None
    return MemoryItem(
        key=item.key,
        content=text,
        priority=item.priority,
        kind=item.kind,
        tokens=estimate_tokens(text),
        metadata={**item.metadata, "truncated": True},
    )


__all__ = [
    "PRIORITY_EXPERIENCE",
    "PRIORITY_HISTORY",
    "PRIORITY_OPINION",
    "PRIORITY_SEARCH",
    "PRIORITY_TASK",
    "ComposedContext",
    "ContextBuilder",
    "MemoryItem",
]
