"""经验提炼（design §1.4.5 RSI 经验流，M10）。

从「任务结果 + 执行记录」提炼**候选**经验，四个维度（design §1.4.5）：

- **问题类型**（problem_type）
- **失败模式**（failure_pattern）
- **有效修复模式**（effective_fix）
- **环境坑**（env_trap）

提炼出来的只是**候选** —— 一律 ``pending_adopt``，**人不采纳就永不生效**
（X10：v1 不做 RSI 自动生效）。经验也不许由模型编：每一维都来自任务记录里的
事实字段，缺就是缺。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

#: 四个提炼维度
DIM_PROBLEM_TYPE = "problem_type"
DIM_FAILURE_PATTERN = "failure_pattern"
DIM_EFFECTIVE_FIX = "effective_fix"
DIM_ENV_TRAP = "env_trap"

DIMENSIONS = (DIM_PROBLEM_TYPE, DIM_FAILURE_PATTERN, DIM_EFFECTIVE_FIX, DIM_ENV_TRAP)


@dataclass(frozen=True)
class TaskOutcome:
    """任务结果与执行记录（提炼的输入）。

    每一维都是**事实字段**，不是叙述 —— 提炼器不猜、不补。
    """

    module: str
    problem_type: str
    failure_pattern: str | None = None
    effective_fix: str | None = None
    env_trap: str | None = None
    ticket_id: uuid.UUID | None = None
    round_no: int | None = None


@dataclass(frozen=True)
class CandidateExperience:
    """一条候选经验。"""

    scope: str
    pattern: str
    dimension: str


class ExperienceExtractor:
    """把任务结果拆成四个维度的候选经验。"""

    def extract(self, outcome: TaskOutcome) -> list[CandidateExperience]:
        """提炼候选经验。**缺的事实不补** —— 那一维就不产出。"""
        values = {
            DIM_PROBLEM_TYPE: outcome.problem_type,
            DIM_FAILURE_PATTERN: outcome.failure_pattern,
            DIM_EFFECTIVE_FIX: outcome.effective_fix,
            DIM_ENV_TRAP: outcome.env_trap,
        }
        candidates: list[CandidateExperience] = []
        for dimension in DIMENSIONS:
            text = (values[dimension] or "").strip()
            if not text:
                continue
            candidates.append(
                CandidateExperience(
                    scope=outcome.module,
                    pattern=f"[{dimension}] {text}",
                    dimension=dimension,
                )
            )
        return candidates


__all__ = [
    "DIMENSIONS",
    "DIM_EFFECTIVE_FIX",
    "DIM_ENV_TRAP",
    "DIM_FAILURE_PATTERN",
    "DIM_PROBLEM_TYPE",
    "CandidateExperience",
    "ExperienceExtractor",
    "TaskOutcome",
]
