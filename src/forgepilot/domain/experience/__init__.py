"""RSI 经验（M10，design §1.4.5 RSI 经验流）。

**只入库 + 人工采纳，不自动生效**（X10）。经验以**上下文**形式注入 Harness，
不改 Agent 参数、不改调度策略、不改提示词（AC-17）。
"""

from forgepilot.domain.experience.extractor import (
    DIM_EFFECTIVE_FIX,
    DIM_ENV_TRAP,
    DIM_FAILURE_PATTERN,
    DIM_PROBLEM_TYPE,
    DIMENSIONS,
    CandidateExperience,
    ExperienceExtractor,
    TaskOutcome,
)
from forgepilot.domain.experience.retriever import ExperienceContext, ExperienceRetriever
from forgepilot.domain.experience.store import (
    STATE_ADOPTED,
    STATE_PENDING_ADOPT,
    STATE_REJECTED,
    ExperienceRef,
    ExperienceStore,
)

__all__ = [
    "DIMENSIONS",
    "DIM_EFFECTIVE_FIX",
    "DIM_ENV_TRAP",
    "DIM_FAILURE_PATTERN",
    "DIM_PROBLEM_TYPE",
    "STATE_ADOPTED",
    "STATE_PENDING_ADOPT",
    "STATE_REJECTED",
    "CandidateExperience",
    "ExperienceContext",
    "ExperienceExtractor",
    "ExperienceRef",
    "ExperienceRetriever",
    "ExperienceStore",
    "TaskOutcome",
]
