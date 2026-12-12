"""预算控制（design §6.2 时延预算 / proposal PERF-03）。

**两类预算，缺一不可**：

- **token 预算**：模型上下文能装多少。超了要么裁剪上下文，要么停 —— 但裁剪
  本身也有下限（最小可用上下文），再往下就必须停。
- **墙钟预算**：一轮修复能跑多久。PERF-03 给 Agent Loop 阶段留了 20min；
  模型慢、CI 慢都可能吃掉它。

**任一耗尽即触发停止** —— 不是「先看 token 再看时间」，而是两者并行判定：
墙钟到了就算 token 还剩一半也得停，否则一轮修复能拖到天亮。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum

#: 单轮修复的 Agent Loop 阶段耗时预算（design §6.2，PERF-03 分解项）
AGENT_LOOP_PHASE_BUDGET_SECONDS = 20 * 60


class BudgetKind(StrEnum):
    """预算的种类。"""

    TOKEN = "token"  # noqa: S105 - 预算种类，不是密钥
    WALL_CLOCK = "wall_clock"


class BudgetState(StrEnum):
    """预算状态。"""

    OK = "ok"
    EXHAUSTED = "exhausted"


@dataclass
class Budget:
    """一轮修复的预算。

    ``clock`` 可注入 —— 测试里用假时钟，墙钟预算才能被确定性地验证。
    """

    max_tokens: int
    max_wall_clock_seconds: float
    used_tokens: int = 0
    started_at: float = field(default_factory=time.monotonic)
    clock: object = field(default=time.monotonic, repr=False)

    def __post_init__(self) -> None:
        self.started_at = float(self.clock())  # type: ignore[operator]

    # -- token --------------------------------------------------------------
    @property
    def remaining_tokens(self) -> int:
        return max(0, self.max_tokens - self.used_tokens)

    def consume_tokens(self, count: int) -> None:
        """记一次 token 消耗。"""
        self.used_tokens += max(0, count)

    def fits(self, count: int) -> bool:
        """还装得下这么多 token 吗。"""
        return count <= self.remaining_tokens

    # -- 墙钟 ---------------------------------------------------------------
    @property
    def elapsed_seconds(self) -> float:
        return float(self.clock()) - self.started_at  # type: ignore[operator]

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.max_wall_clock_seconds - self.elapsed_seconds)

    # -- 判定 ---------------------------------------------------------------
    def exhausted_kind(self) -> BudgetKind | None:
        """返回先耗尽的那一项；都没耗尽则返回 None。

        两者**同时**耗尽时按 token 优先 —— token 耗尽意味着上下文装不下，
        是更根本的问题。
        """
        if self.used_tokens >= self.max_tokens:
            return BudgetKind.TOKEN
        if self.elapsed_seconds >= self.max_wall_clock_seconds:
            return BudgetKind.WALL_CLOCK
        return None

    def state(self) -> BudgetState:
        return BudgetState.EXHAUSTED if self.exhausted_kind() else BudgetState.OK

    def describe(self) -> str:
        return (
            f"token {self.used_tokens}/{self.max_tokens}，"
            f"墙钟 {self.elapsed_seconds:.1f}s/{self.max_wall_clock_seconds:.0f}s"
        )


def estimate_tokens(text: str) -> int:
    """粗略估算 token 数。

    **不追求精确** —— 它只用来判断「还装得下吗」。真实用量由模型返回，
    这里估多了宁可裁剪也不该撑爆上下文。
    """
    # 拉丁字符约 4 字符/token，中文约 1.5 字符/token；取两者混合估计。
    ascii_chars = sum(1 for char in text if ord(char) < 128)
    wide_chars = len(text) - ascii_chars
    return int(ascii_chars / 4 + wide_chars / 1.5) + 1


__all__ = [
    "AGENT_LOOP_PHASE_BUDGET_SECONDS",
    "Budget",
    "BudgetKind",
    "BudgetState",
    "estimate_tokens",
]
