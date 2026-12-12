"""Task 21 验收：插件容器与工具插件装配。

对应 tasks-v1.md「Task 21」的 6 条验收标准：

1. 容器成功装载 ``pl-agent-core`` / ``pl-ai`` 与三个工具插件，并完成生命周期启动
2. 三个工具插件各自实现 ``ToolPlugin`` 协议的 ``invoke(tool_name, payload)``
3. 插件只依赖 ``TaskContext`` 提供的四个能力
4. 静态检查：插件代码不 import ``forgepilot.domain``
5. 单个插件抛出异常不影响其他插件与宿主进程存活
6. 插件清单与 design §3.5.2 的表格一致（5 项）
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from forgepilot.host.plugins.agent_core import AgentCorePlugin
from forgepilot.host.plugins.assembly import build_container
from forgepilot.host.plugins.build_ci import BuildCiPlugin
from forgepilot.host.plugins.container import PLUGIN_MANIFEST, PluginContainer
from forgepilot.host.plugins.git import GitPlugin
from forgepilot.host.plugins.protocols import (
    ArtifactRef,
    CommandResult,
    ToolPlugin,
    WorkspaceFile,
)
from forgepilot.host.plugins.search import CodeSearchPlugin

SRC = Path(__file__).resolve().parents[2] / "src"
PLUGIN_DIR = SRC / "forgepilot" / "host" / "plugins"


class FakeWorkspace:
    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.root = "/workspace"
        self._files = files or {}

    async def read(self, path: str) -> WorkspaceFile:
        return WorkspaceFile(path=path, content=self._files[path])

    async def write(self, path: str, content: str) -> None:
        self._files[path] = content

    async def list_files(self, path: str = "") -> list[str]:
        return sorted(self._files)


class FakeContext:
    """记录插件用到的宿主能力调用。"""

    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.workspace = FakeWorkspace(files)
        self.commands: list[str] = []
        self.progress: list[tuple[str, str]] = []
        self.artifacts: list[tuple[str, int]] = []
        self._fail_command = False

    async def run_command(self, cmd: str) -> CommandResult:
        self.commands.append(cmd)
        if self._fail_command:
            return CommandResult(command=cmd, exit_code=1, stderr="模拟失败")
        return CommandResult(command=cmd, exit_code=0, stdout="ok")

    async def emit_progress(self, step: str, summary: str) -> None:
        self.progress.append((step, summary))

    async def append_artifact(self, kind: str, content: bytes) -> ArtifactRef:
        self.artifacts.append((kind, len(content)))
        return ArtifactRef(kind=kind, object_key=f"runs/{kind}", sha256="a" * 64, size=len(content))


class StubGit:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def create_branch(self, **kwargs: Any) -> Any:
        self.calls.append(("branch", kwargs))
        return type("R", (), {"body": {"branch": kwargs["branch"]}})()

    async def push_commit(self, **kwargs: Any) -> Any:
        self.calls.append(("commit", kwargs))
        return type("R", (), {"body": {"ok": True}})()

    async def create_pull_request(self, **kwargs: Any) -> Any:
        self.calls.append(("pr", kwargs))
        return type("R", (), {"body": {"pr_no": "42"}})()


class StubCi:
    async def trigger_run(self, **kwargs: Any) -> Any:
        return type("R", (), {"body": {"run_id": "run-1"}})()


# ---------------------------------------------------------------------------
# 验收标准 6：插件清单与 design §3.5.2 一致
# ---------------------------------------------------------------------------
def test_manifest_matches_the_design_table() -> None:
    """清单已冻结：5 项，不多不少。"""
    assert PLUGIN_MANIFEST == (
        "pl-agent-core",
        "pl-ai",
        "code-search",
        "git",
        "build-ci",
    )


async def test_container_loads_the_frozen_manifest() -> None:
    """验收标准 1：容器装载全部 5 个插件并完成生命周期启动。"""
    context = FakeContext()
    container = build_container(context)

    assert container.names == PLUGIN_MANIFEST
    assert container.missing_from_manifest() == ()
    assert container.extra_beyond_manifest() == ()

    await container.start()
    assert container.started is True

    await container.stop()
    assert container.started is False


# ---------------------------------------------------------------------------
# 验收标准 2：三个工具插件实现 ToolPlugin 协议
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "factory",
    [
        lambda ctx: CodeSearchPlugin(ctx),
        lambda ctx: GitPlugin(ctx, StubGit()),
        lambda ctx: BuildCiPlugin(ctx, StubCi()),
        lambda ctx: AgentCorePlugin(ctx),
    ],
)
def test_tool_plugins_implement_the_protocol(factory: Any) -> None:
    plugin = factory(FakeContext())
    assert isinstance(plugin, ToolPlugin)
    assert callable(plugin.invoke)


async def test_code_search_plugin_searches_the_workspace() -> None:
    """代码检索只经 ``workspace`` 读文件。"""
    context = FakeContext(
        {
            "src/a.ts": "const retry = 3\n",
            "src/b.ts": "function loop() {}\n",
            "src/c.ts": "retryLimit = 10\n",
        }
    )
    plugin = CodeSearchPlugin(context)

    result = await plugin.invoke("search", {"query": "retry"})

    assert result["ok"] is True
    assert result["count"] == 2
    assert {match["path"] for match in result["matches"]} == {"src/a.ts", "src/c.ts"}
    assert context.progress, "插件应经 emit_progress 回报进度"


async def test_git_plugin_uses_the_injected_capability() -> None:
    """Git 插件经**注入**的能力调代码托管，不自己 import 适配器。"""
    context = FakeContext()
    git = StubGit()
    plugin = GitPlugin(context, git)

    result = await plugin.invoke("branch", {"ticket_no": "FP-1048", "base_commit": "abc"})

    assert result["ok"] is True
    assert result["branch"] == "forgepilot/FP-1048"
    assert git.calls[0][0] == "branch"


async def test_build_ci_plugin_runs_local_commands() -> None:
    """本地构建经宿主 ``run_command``（白名单在宿主侧）。"""
    context = FakeContext()
    plugin = BuildCiPlugin(context, StubCi())

    result = await plugin.invoke("build", {"commands": ["npm ci", "npm run build"]})

    assert result["ok"] is True
    assert context.commands == ["npm ci", "npm run build"]


async def test_build_ci_plugin_stops_on_first_failure() -> None:
    context = FakeContext()
    context._fail_command = True
    plugin = BuildCiPlugin(context, StubCi())

    result = await plugin.invoke("build", {"commands": ["npm ci", "npm run build"]})

    assert result["ok"] is False
    assert context.commands == ["npm ci"], "失败后不应继续跑后面的命令"


async def test_ci_requires_a_fixed_command_set() -> None:
    """不允许临时拼装命令（design §3.5.2）。"""
    plugin = BuildCiPlugin(FakeContext(), StubCi())

    result = await plugin.invoke("ci", {"project": "p", "ref": "main"})

    assert result["ok"] is False
    assert "command_set" in result["error"]


# ---------------------------------------------------------------------------
# 验收标准 3：插件只依赖 TaskContext
# ---------------------------------------------------------------------------
async def test_plugins_only_use_context_capabilities() -> None:
    """插件触达外部只能经 workspace / run_command / emit_progress / append_artifact。"""
    context = FakeContext({"a.ts": "x"})
    plugin = CodeSearchPlugin(context)

    await plugin.invoke("search", {"query": "x"})

    assert context.progress, "必须用 emit_progress"
    # 插件没有别的出口：它拿到的只有 context
    assert set(dir(plugin)) & {"_db", "_session", "_engine"} == set()


# ---------------------------------------------------------------------------
# 验收标准 4：插件不 import 领域层（静态门禁）
# ---------------------------------------------------------------------------
def test_plugins_do_not_import_the_domain_layer() -> None:
    """插件代码**不得** import ``forgepilot.domain``（规则 R4）。"""
    offenders: list[str] = []
    for path in sorted(PLUGIN_DIR.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if re.search(r"^\s*(from|import)\s+forgepilot\.domain", text, re.MULTILINE):
            offenders.append(path.relative_to(SRC).as_posix())
    assert offenders == [], f"插件不得反向依赖领域层：{offenders}"


def test_plugins_do_not_import_model_training_code() -> None:
    """X5 红线：不含模型训练 / 微调 / 权重相关代码。"""
    forbidden = re.compile(
        r"\b(torch|tensorflow|keras|transformers|peft|accelerate|train_step|fine_tune)\b",
        re.IGNORECASE,
    )
    offenders: list[str] = []
    for path in sorted(PLUGIN_DIR.rglob("*.py")):
        if forbidden.search(path.read_text(encoding="utf-8")):
            offenders.append(path.relative_to(SRC).as_posix())
    assert offenders == [], f"插件层不得含训练相关代码：{offenders}"


# ---------------------------------------------------------------------------
# 验收标准 5：单个插件抛异常不影响其它插件与宿主
# ---------------------------------------------------------------------------
class ExplodingPlugin:
    name = "exploding"

    async def invoke(self, tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("插件内部炸了")

    async def on_start(self) -> None:
        raise RuntimeError("启动就炸")


async def test_plugin_failure_does_not_break_the_container() -> None:
    context = FakeContext()
    container = build_container(context)
    container.register(ExplodingPlugin())

    await container.start()  # 启动失败不影响其它插件
    assert container.started is True

    result = await container.invoke("exploding", "boom", {})
    assert result.ok is False
    assert "炸了" in result.error

    # 其它插件照常工作
    ok_result = await container.invoke("code-search", "search", {"query": "x"})
    assert ok_result.ok is True


async def test_invoking_an_unloaded_plugin_is_a_structured_failure() -> None:
    container = PluginContainer(FakeContext())

    result = await container.invoke("ghost", "anything", {})

    assert result.ok is False
    assert "未装载" in result.error


async def test_model_plugin_reports_missing_capability() -> None:
    """未装配模型时调用即报错，不静默成功。"""
    container = build_container(FakeContext())

    result = await container.invoke("pl-ai", "complete", {"schema": dict, "messages": []})

    assert result.ok is False
    assert "未装配" in result.error
