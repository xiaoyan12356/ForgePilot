"""用模型做意图分类（实现 :class:`IntentClassifier` 端口）。

模型不可用 / 输出不合规 → **抛异常**，由 :class:`IntentPlanner` 降级为只读能力
（Task 31 验收标准 8：明确告知，不静默失败）。

**密钥只从环境变量读**，绝不进代码库。
"""

from __future__ import annotations

import os
from typing import Any, Literal

from pydantic import BaseModel, Field

from forgepilot.adapters.pl_ai import PlAi

#: 分类提示词 —— 只判意图，不做别的事
SYSTEM_PROMPT = """你是缺陷工单系统的意图分类器。只回答一个 JSON 对象，不要解释、不要思考过程。
JSON 格式：{"intent": "list" | "start_repair", "ticket_refs": ["FP-1043"]}
- intent=list：查询 / 列表类请求（我有哪些、看看某张单、什么状态）
- intent=start_repair：要求开工 / 修复某张单
- ticket_refs：消息里明确提到的工单号，没有就空数组"""

#: 环境变量
ENV_BASE_URL = "FORGEPILOT_MODEL_BASE_URL"
ENV_API_KEY = "FORGEPILOT_MODEL_API_KEY"
ENV_MODEL_NAME = "FORGEPILOT_MODEL_NAME"
ENV_PROVIDER = "FORGEPILOT_MODEL_PROVIDER"

#: 没配模型名时的默认
DEFAULT_MODEL_NAME = "minimax-m3"
DEFAULT_PROVIDER = "openai-compatible"


class IntentResult(BaseModel):
    """模型的分类结果。"""

    intent: Literal["list", "start_repair"]
    ticket_refs: list[str] = Field(default_factory=list)


class ModelIntentClassifier:
    """调模型判意图。"""

    def __init__(self, model: PlAi) -> None:
        self._model = model

    @classmethod
    def from_env(cls) -> ModelIntentClassifier | None:
        """按环境变量装一个分类器；没配模型 → 返回 None（M9 降级为只读）。"""
        base_url = os.environ.get(ENV_BASE_URL)
        api_key = os.environ.get(ENV_API_KEY)
        if not base_url or not api_key:
            return None
        model = PlAi(
            provider=os.environ.get(ENV_PROVIDER, DEFAULT_PROVIDER),
            model=os.environ.get(ENV_MODEL_NAME, DEFAULT_MODEL_NAME),
            base_url=base_url,
            api_key=api_key,
        )
        return cls(model)

    async def aclose(self) -> None:
        """关掉底层模型适配器的 HTTP 客户端。"""
        await self._model.aclose()

    async def classify(self, *, message: str) -> dict[str, Any]:
        """分类一句话。模型不可用 / 输出不合规 → 抛异常（由调用方降级）。"""
        result = await self._model.complete_structured(
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": message},
            ],
            IntentResult,
        )
        return {"intent": result.intent, "ticket_refs": list(result.ticket_refs)}


__all__ = [
    "DEFAULT_MODEL_NAME",
    "DEFAULT_PROVIDER",
    "ENV_API_KEY",
    "ENV_BASE_URL",
    "ENV_MODEL_NAME",
    "ENV_PROVIDER",
    "SYSTEM_PROMPT",
    "IntentResult",
    "ModelIntentClassifier",
]
