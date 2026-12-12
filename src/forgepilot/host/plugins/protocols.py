"""插件能力接口（design §3.5.2 / ADR-002）。

三条硬规则：

1. **插件只依赖 :class:`TaskContext`**（工作区 / 跑命令 / 发进度 / 追加产物），
   不得反向依赖领域层（规则 R4）。
2. **插件清单已冻结**（v1 共 5 项）：``pl-agent-core`` / ``pl-ai`` / 代码检索 /
   Git / 构建-CI。多一项少一项都算偏离设计。
3. **单个插件抛异常不得拖垮宿主** —— 异常在容器边界被隔离成结构化失败。

> **为什么不是 Cordis**：ADR-002 原定用 Cordis 作插件容器，但 Cordis **没有公开发布源**
> （PyPI 上的 ``cordis`` 是 0.0.0 空壳占位，两个 GitHub 仓库均 404）——
> 见 tasks-v1.md 的前置假设 A-A6。本容器**直接实现同一套插件模型**（注册 / 生命周期 /
> 能力隔离），语义不变，只换实现。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class CommandResult:
    """宿主侧命令执行结果。"""

    command: str
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass(frozen=True)
class ArtifactRef:
    """产物引用（design §4.4：内容寻址 + 对象存储直链）。"""

    kind: str
    object_key: str
    sha256: str
    size: int = 0
    produced_by_run_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "object_key": self.object_key,
            "sha256": self.sha256,
            "size": self.size,
        }
        if self.produced_by_run_id:
            payload["produced_by_run_id"] = self.produced_by_run_id
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        return payload


@dataclass(frozen=True)
class WorkspaceFile:
    """工作区里的一个文件。"""

    path: str
    content: str


@runtime_checkable
class Workspace(Protocol):
    """受限工作区（design §5.3）。

    属性声明成**只读 property** —— 这样具体的工作区类型（测试替身、云端 VM、
    本地设备）是它的协变子类型，插件才能接受任意实现。
    """

    @property
    def root(self) -> str: ...

    async def read(self, path: str) -> WorkspaceFile: ...

    async def write(self, path: str, content: str) -> None: ...

    async def list_files(self, path: str = "") -> list[str]: ...


@runtime_checkable
class TaskContext(Protocol):
    """宿主提供给插件的能力（design §3.5.2）。

    插件**只能**通过它触达外部 —— 不能直接开连接、不能直接调领域层。
    """

    @property
    def workspace(self) -> Workspace: ...

    async def run_command(self, cmd: str) -> CommandResult: ...

    async def emit_progress(self, step: str, summary: str) -> None: ...

    async def append_artifact(self, kind: str, content: bytes) -> ArtifactRef: ...


@runtime_checkable
class ToolPlugin(Protocol):
    """工具插件协议（design §3.5.2）。"""

    name: str

    async def invoke(self, tool_name: str, payload: dict[str, Any]) -> dict[str, Any]: ...


@runtime_checkable
class ModelProvider(Protocol):
    """模型提供方（由 pl-ai 实现，业务侧不直接依赖 transport 层）。

    签名与 :class:`forgepilot.adapters.pl_ai.PlAi` 一致 —— design §3.5.2 把它
    写成 ``(prompt: str, schema: type)``，那是示意；实际实现以多消息结构为准，
    协议按实现对齐才能真的做类型判定。
    """

    async def complete_structured(
        self, messages: Sequence[dict[str, Any]], schema: type
    ) -> Any: ...

    def stream_chat(self, messages: list[dict[str, Any]]) -> AsyncIterator[str]: ...


@runtime_checkable
class GitCapability(Protocol):
    """代码托管能力（由 ``adapters.git.GitAdapter`` 实现，经注入交给插件）。

    插件**不 import 适配器** —— 只声明自己需要什么形状，由宿主装配时注入。
    这样插件既不反向依赖领域层，也不绑定具体适配器实现。
    """

    async def create_branch(
        self, *, project: str, branch: str, base_commit: str, idempotency_key: str | None = None
    ) -> Any: ...

    async def push_commit(
        self,
        *,
        project: str,
        branch: str,
        commit_message: str,
        actions: list[dict[str, str]],
        idempotency_key: str | None = None,
    ) -> Any: ...

    async def create_pull_request(
        self,
        *,
        project: str,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
        idempotency_key: str | None = None,
    ) -> Any: ...


@runtime_checkable
class CiCapability(Protocol):
    """流水线能力（由 ``adapters.ci.CiAdapter`` 实现）。"""

    async def trigger_run(
        self,
        *,
        project: str,
        ref: str,
        command_set: list[str],
        idempotency_key: str | None = None,
    ) -> Any: ...


__all__ = [
    "ArtifactRef",
    "CiCapability",
    "CommandResult",
    "GitCapability",
    "ModelProvider",
    "TaskContext",
    "ToolPlugin",
    "Workspace",
    "WorkspaceFile",
]
