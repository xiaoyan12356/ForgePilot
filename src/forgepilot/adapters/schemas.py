"""模型结构化输出的 schema。

这些 schema 是**模型输出与业务之间的契约**：模型返回的内容必须能通过 schema
校验才算有效，否则一律按坏数据丢弃（design ADR-003 / EDGE-05）。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    """结构化输出的公共约束。

    ``extra="forbid"``：模型多吐出来的字段一律视为坏数据 —— 让「模型想说什么
    就说什么」变成「模型必须按约定说」，否则下游无从判断哪些字段可信。
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class TriageExtraction(StrictModel):
    """初筛抽取的四要素（design §2.3.1 / §4.2.1）。

    四个字段都允许为空 —— **是否「可修」由就绪判定决定，不由模型决定**
    （design §4.2.1：初筛只判定「可不可修 + 缺什么」）。
    """

    repairable: bool = Field(description="是否具备修复条件（信息齐全时为真）")
    affected_version: str | None = Field(default=None, description="受影响版本")
    reproduce_condition: str | None = Field(default=None, description="复现条件")
    expected_behavior: str | None = Field(default=None, description="预期行为")
    target_branch: str | None = Field(default=None, description="目标分支")


class SummaryExtraction(StrictModel):
    """通用的结构化摘要。"""

    summary: str = Field(description="一句话摘要")
    confidence: Literal["low", "medium", "high"] = Field(description="置信度档位")
    reasons: list[str] = Field(default_factory=list, description="判断依据")
