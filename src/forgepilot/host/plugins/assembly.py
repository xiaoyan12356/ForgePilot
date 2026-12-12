"""插件装配（design §3.5.2）。

把 5 个插件装进容器，并启动生命周期。**装配顺序即优先级**。

插件清单与 design §3.5.2 的表格一一对应（不多不少）—— 这条由
``tests/host/test_plugins.py`` 守住。
"""

from __future__ import annotations

from typing import Any

from forgepilot.host.plugins.agent_core import AgentCorePlugin, LoopRunner
from forgepilot.host.plugins.build_ci import BuildCiPlugin
from forgepilot.host.plugins.container import PluginContainer
from forgepilot.host.plugins.git import GitPlugin
from forgepilot.host.plugins.model import PlAiPlugin
from forgepilot.host.plugins.protocols import (
    CiCapability,
    GitCapability,
    ModelProvider,
    TaskContext,
)
from forgepilot.host.plugins.search import CodeSearchPlugin


def build_container(
    context: TaskContext,
    *,
    model: ModelProvider | None = None,
    git: GitCapability | None = None,
    ci: CiCapability | None = None,
    loop: LoopRunner | None = None,
) -> PluginContainer:
    """装配全部 5 个插件。"""
    container = PluginContainer(context)
    container.register(AgentCorePlugin(context, loop))
    model_plugin = (
        PlAiPlugin(context, model) if model is not None else _UnconfiguredModelPlugin(context)
    )
    container.register(model_plugin)
    container.register(CodeSearchPlugin(context))
    git_plugin = GitPlugin(context, git) if git is not None else _UnconfiguredGitPlugin(context)
    container.register(git_plugin)
    container.register(BuildCiPlugin(context, ci))
    return container


class _UnconfiguredModelPlugin(PlAiPlugin):
    """未装配模型时的占位 —— 调用即报错，不静默成功。"""

    def __init__(self, context: TaskContext) -> None:
        super().__init__(context, _MissingModel())


class _UnconfiguredGitPlugin(GitPlugin):
    """未装配 Git 能力时的占位。"""

    def __init__(self, context: TaskContext) -> None:
        super().__init__(context, _MissingGit())


class _MissingModel:
    async def complete_structured(self, messages: Any, schema: Any) -> Any:
        raise RuntimeError("模型能力未装配")

    def stream_chat(self, messages: Any) -> Any:
        raise RuntimeError("模型能力未装配")


class _MissingGit:
    async def create_branch(self, **kwargs: Any) -> Any:
        raise RuntimeError("Git 能力未装配")

    async def push_commit(self, **kwargs: Any) -> Any:
        raise RuntimeError("Git 能力未装配")

    async def create_pull_request(self, **kwargs: Any) -> Any:
        raise RuntimeError("Git 能力未装配")


__all__ = ["build_container"]
