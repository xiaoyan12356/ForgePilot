"""``pl-agent-core`` 插件（design §3.5.2：Agent Loop 主循环，架构图指定）。

插件本身**不含**循环逻辑 —— 它是 Agent Loop 的插件外壳：宿主装配时把循环
执行器注入进来（循环实现在 :mod:`forgepilot.host.agent_loop`，Task 24）。
这样插件边界（只依赖 :class:`TaskContext`）与循环实现解耦。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from forgepilot.host.plugins.protocols import TaskContext

#: 循环执行器签名：吃一份任务载荷，吐一份执行结果
LoopRunner = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


class AgentCorePlugin:
    """Agent Loop 的插件外壳。"""

    name = "pl-agent-core"
    provides = "agent_loop"

    def __init__(self, context: TaskContext, runner: LoopRunner | None = None) -> None:
        self._context = context
        self._runner = runner

    async def invoke(self, tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        if tool_name != "run":
            return {"ok": False, "error": f"未知工具 {tool_name}"}
        if self._runner is None:
            return {"ok": False, "error": "Agent Loop 未装配"}
        result = await self._runner(payload)
        await self._context.emit_progress("agent_loop.finished", "Agent Loop 执行完毕")
        return {"ok": True, "result": result}


__all__ = ["AgentCorePlugin", "LoopRunner"]
