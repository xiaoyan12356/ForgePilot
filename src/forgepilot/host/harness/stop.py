"""停止条件（design §1.1 ④ 宿主层）。

四种触发，**任一命中即停**：

============  ==================================================
触发          含义
============  ==================================================
步数上限      迭代次数到顶 —— 不无限占用执行机
验收扫描通过  改好了 —— 不用再迭代
token 预算    上下文装不下了
墙钟预算      时间到了
============  ==================================================

**验收扫描通过优先于步数上限**：同一轮里两者同时成立时，说明「改好了」是更有
信息量的结论（而不是「撞上限了才碰巧改好」）。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from forgepilot.host.harness.budget import Budget, BudgetKind


class StopReason(StrEnum):
    """停止原因。"""

    STEP_LIMIT = "step_limit"
    ACCEPTANCE_PASSED = "acceptance_passed"
    TOKEN_BUDGET = "token_budget"  # noqa: S105 - 停止原因，不是密钥
    WALL_CLOCK_BUDGET = "wall_clock_budget"
    NOT_STOPPED = "not_stopped"


@dataclass(frozen=True)
class StopDecision:
    """一次停止判定。"""

    should_stop: bool
    reason: StopReason = StopReason.NOT_STOPPED
    detail: str = ""

    def to_payload(self) -> dict[str, object]:
        return {
            "should_stop": self.should_stop,
            "reason": self.reason.value,
            "detail": self.detail,
        }


class StopController:
    """停止条件控制器。"""

    def __init__(self, *, max_steps: int, budget: Budget) -> None:
        self._max_steps = max_steps
        self._budget = budget

    @property
    def max_steps(self) -> int:
        return self._max_steps

    def evaluate(
        self,
        *,
        step: int,
        acceptance_passed: bool = False,
    ) -> StopDecision:
        """判定这一轮要不要停。"""
        if acceptance_passed:
            return StopDecision(
                should_stop=True,
                reason=StopReason.ACCEPTANCE_PASSED,
                detail="验收扫描通过",
            )

        exhausted = self._budget.exhausted_kind()
        if exhausted is BudgetKind.TOKEN:
            return StopDecision(
                should_stop=True,
                reason=StopReason.TOKEN_BUDGET,
                detail=f"token 预算耗尽（{self._budget.describe()}）",
            )
        if exhausted is BudgetKind.WALL_CLOCK:
            return StopDecision(
                should_stop=True,
                reason=StopReason.WALL_CLOCK_BUDGET,
                detail=f"墙钟预算耗尽（{self._budget.describe()}）",
            )

        if step >= self._max_steps:
            return StopDecision(
                should_stop=True,
                reason=StopReason.STEP_LIMIT,
                detail=f"已达步数上限 {self._max_steps}",
            )

        return StopDecision(should_stop=False)


__all__ = ["StopController", "StopDecision", "StopReason"]
