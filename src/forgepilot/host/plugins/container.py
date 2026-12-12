"""插件容器（design §3.5.2 / ADR-002）。

**替代 Cordis 的原因**：Cordis 没有公开发布源（tasks-v1.md 前置假设 A-A6）——
本容器直接实现同一套插件模型（注册 / 生命周期 / 能力隔离），语义不变，只换实现。

三条行为约定：

1. **清单冻结**：v1 共 5 个插件（``pl-agent-core`` / ``pl-ai`` / 代码检索 / Git /
   构建-CI）。多一项少一项都是偏离设计。
2. **生命周期**：装载 → 启动 → 调用 → 停止。插件可实现 ``on_start`` / ``on_stop``，
   缺省即无动作。
3. **异常隔离**：单个插件抛异常**不影响**其它插件，也**不影响宿主进程存活** ——
   异常在容器边界被转成结构化失败结果（``ok=False`` + 错误信息）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from forgepilot.common.observability.logging import log_event
from forgepilot.host.plugins.protocols import TaskContext, ToolPlugin

logger = logging.getLogger(__name__)

#: design §3.5.2 冻结的插件清单（v1）
PLUGIN_MANIFEST: tuple[str, ...] = (
    "pl-agent-core",
    "pl-ai",
    "code-search",
    "git",
    "build-ci",
)


@runtime_checkable
class LifecyclePlugin(Protocol):
    """带生命周期的插件（可选实现）。"""

    async def on_start(self) -> None: ...

    async def on_stop(self) -> None: ...


@dataclass(frozen=True)
class InvocationResult:
    """一次插件调用的结果。"""

    plugin: str
    tool: str
    ok: bool
    result: dict[str, Any] = None  # type: ignore[assignment]
    error: str = ""

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"plugin": self.plugin, "tool": self.tool, "ok": self.ok}
        if self.ok:
            payload["result"] = self.result
        else:
            payload["error"] = self.error
        return payload


class PluginContainer:
    """插件容器。"""

    def __init__(self, context: TaskContext) -> None:
        self._context = context
        self._plugins: dict[str, ToolPlugin] = {}
        self._started = False

    # -- 装载 ---------------------------------------------------------------
    def register(self, plugin: ToolPlugin) -> None:
        """注册一个插件。重复注册同名插件会覆盖 —— 装配顺序即优先级。"""
        if not isinstance(plugin, ToolPlugin):
            raise TypeError(f"插件 {plugin!r} 未实现 ToolPlugin 协议")
        self._plugins[plugin.name] = plugin

    def register_all(self, plugins: list[ToolPlugin]) -> None:
        for plugin in plugins:
            self.register(plugin)

    @property
    def names(self) -> tuple[str, ...]:
        """已装载的插件名（按注册顺序）。"""
        return tuple(self._plugins)

    @property
    def manifest(self) -> tuple[str, ...]:
        """design §3.5.2 冻结的插件清单。"""
        return PLUGIN_MANIFEST

    def missing_from_manifest(self) -> tuple[str, ...]:
        """清单里还没装载的插件。"""
        return tuple(name for name in PLUGIN_MANIFEST if name not in self._plugins)

    def extra_beyond_manifest(self) -> tuple[str, ...]:
        """清单之外的插件（v1 不允许）。"""
        return tuple(name for name in self._plugins if name not in PLUGIN_MANIFEST)

    # -- 生命周期 -----------------------------------------------------------
    async def start(self) -> None:
        """启动全部插件。某个插件启动失败**不影响**其它插件。"""
        for name, plugin in self._plugins.items():
            starter = getattr(plugin, "on_start", None)
            if starter is None:
                continue
            try:
                await starter()
            except Exception as exc:  # 插件异常不得拖垮宿主
                log_event(
                    logger,
                    "plugin.start_failed",
                    level=logging.ERROR,
                    error_code="PLUGIN_START_FAILED",
                    plugin=name,
                    detail=str(exc),
                )
        self._started = True

    async def stop(self) -> None:
        for name, plugin in self._plugins.items():
            stopper = getattr(plugin, "on_stop", None)
            if stopper is None:
                continue
            try:
                await stopper()
            except Exception as exc:
                log_event(
                    logger,
                    "plugin.stop_failed",
                    level=logging.WARNING,
                    error_code="PLUGIN_STOP_FAILED",
                    plugin=name,
                    detail=str(exc),
                )
        self._started = False

    @property
    def started(self) -> bool:
        return self._started

    # -- 调用 ---------------------------------------------------------------
    async def invoke(
        self,
        plugin_name: str,
        tool_name: str,
        payload: dict[str, Any] | None = None,
    ) -> InvocationResult:
        """调用某个插件的某个工具。异常在边界被隔离。"""
        plugin = self._plugins.get(plugin_name)
        if plugin is None:
            return InvocationResult(
                plugin=plugin_name,
                tool=tool_name,
                ok=False,
                error=f"插件 {plugin_name} 未装载",
            )
        try:
            result = await plugin.invoke(tool_name, payload or {})
        except Exception as exc:
            log_event(
                logger,
                "plugin.invoke_failed",
                level=logging.ERROR,
                error_code="PLUGIN_INVOKE_FAILED",
                plugin=plugin_name,
                tool=tool_name,
                detail=str(exc),
            )
            return InvocationResult(
                plugin=plugin_name,
                tool=tool_name,
                ok=False,
                error=str(exc),
            )
        return InvocationResult(
            plugin=plugin_name,
            tool=tool_name,
            ok=True,
            result=result if isinstance(result, dict) else {"value": result},
        )

    async def invoke_tool(
        self,
        tool_name: str,
        payload: dict[str, Any] | None = None,
    ) -> InvocationResult:
        """按工具名调用 —— 工具名在全容器内唯一。"""
        for name, plugin in self._plugins.items():
            if name == tool_name or getattr(plugin, "provides", None) == tool_name:
                return await self.invoke(name, tool_name, payload)
        return InvocationResult(
            plugin="",
            tool=tool_name,
            ok=False,
            error=f"没有插件提供工具 {tool_name}",
        )


__all__ = [
    "PLUGIN_MANIFEST",
    "InvocationResult",
    "LifecyclePlugin",
    "PluginContainer",
]
