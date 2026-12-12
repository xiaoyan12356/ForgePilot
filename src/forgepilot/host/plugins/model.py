"""``pl-ai`` 插件（design §3.5.2：``ModelProvider`` 实现，架构图指定）。

把模型能力包成插件，让 Agent Loop 与其它插件**用同一种方式**取模型 ——
插件之间不互相 import，只认容器里的名字。
"""

from __future__ import annotations

from typing import Any

from forgepilot.host.plugins.protocols import ModelProvider, TaskContext


class PlAiPlugin:
    """模型能力的插件外壳。"""

    name = "pl-ai"
    provides = "model"

    def __init__(self, context: TaskContext, model: ModelProvider) -> None:
        self._context = context
        self._model = model

    async def invoke(self, tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        if tool_name != "complete":
            return {"ok": False, "error": f"未知工具 {tool_name}"}
        schema = payload.get("schema")
        messages = payload.get("messages") or []
        if schema is None:
            return {"ok": False, "error": "缺少 schema"}
        if not isinstance(schema, type):
            return {"ok": False, "error": "schema 必须是类型"}
        result = await self._model.complete_structured(messages, schema)
        await self._context.emit_progress("model.completed", "模型调用完成")
        return {"ok": True, "result": result}


__all__ = ["PlAiPlugin"]
