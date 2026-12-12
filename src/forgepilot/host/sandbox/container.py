"""任务沙箱容器（design §5.3 沙箱与执行安全 / ADR-007）。

**每个任务一个容器实例**，只挂载目标仓库的干净副本。

七条安全约束（design §5.3 的表格逐条对应）：

============  ==========================================================
约束          落地方式
============  ==========================================================
不含可信 Worker  容器**没有**「宿主替沙箱写文件」的通道 —— 产物只能由
              沙箱内的受限进程生成（X13）
工作区        只挂目标仓库副本，不挂宿主敏感路径
网络          **默认拒绝**，白名单出网
命令          固定命令集白名单，``run_command`` 在**宿主侧再校验一次**
资源          CPU / 内存 / 磁盘配额 + 墙钟超时（默认 30min）
文件写        全部进沙箱审计日志
逃逸          非特权、无 host 网络、无宿主 socket
人机共改      工作区脏 → 暂停任务，不覆盖人的改动
============  ==========================================================

「宿主侧再校验一次」是关键：插件侧已经查过白名单，但插件代码**不是可信的** ——
宿主不能假设插件会替自己把关。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from forgepilot.host.plugins.protocols import ArtifactRef, CommandResult
from forgepilot.host.sandbox.audit import SandboxAuditLog
from forgepilot.host.sandbox.workspace import SandboxWorkspace

#: 分支命名固定（design §2.3.2）：``forgepilot/<ticket_no>``
BRANCH_PREFIX = "forgepilot/"

#: 墙钟超时默认 30min（design §5.3「资源」）
DEFAULT_WALL_CLOCK_SECONDS = 30 * 60

#: 固定命令集白名单（与工具插件清单一致 —— design §5.3「命令」）
DEFAULT_ALLOWED_COMMANDS: tuple[str, ...] = (
    "npm ci",
    "npm test",
    "npm run build",
    "npm run typecheck",
    "npm run lint",
    "git status",
    "git diff",
    "git add",
    "git commit",
    "git push",
)


class CommandRejectedError(ValueError):
    """命令不在白名单内 —— 宿主侧拒绝。"""


@dataclass(frozen=True)
class ResourceLimits:
    """容器资源配额。"""

    cpu_cores: float = 2.0
    memory_mb: int = 2048
    disk_mb: int = 4096
    wall_clock_seconds: float = DEFAULT_WALL_CLOCK_SECONDS

    def to_payload(self) -> dict[str, Any]:
        return {
            "cpu_cores": self.cpu_cores,
            "memory_mb": self.memory_mb,
            "disk_mb": self.disk_mb,
            "wall_clock_seconds": self.wall_clock_seconds,
        }


@dataclass(frozen=True)
class NetworkPolicy:
    """容器网络策略。

    **默认拒绝**：白名单之外的端点一律出不去。
    """

    allowed_endpoints: tuple[str, ...] = ()
    default_deny: bool = True

    def allows(self, endpoint: str) -> bool:
        if not self.default_deny:
            return True
        return endpoint in self.allowed_endpoints

    def to_payload(self) -> dict[str, Any]:
        return {
            "default_deny": self.default_deny,
            "allowed_endpoints": list(self.allowed_endpoints),
        }


@dataclass(frozen=True)
class ContainerSpec:
    """容器规格 —— 逃逸防护全写在这里。"""

    name: str
    branch: str
    workspace_root: str
    limits: ResourceLimits = field(default_factory=ResourceLimits)
    network: NetworkPolicy = field(default_factory=NetworkPolicy)
    #: 只挂目标仓库副本；宿主敏感路径绝不出现
    mounts: tuple[str, ...] = ()
    #: **恒为 False** —— 特权容器等于没有沙箱
    privileged: bool = False
    #: **恒为 False** —— host 网络能访问宿主的一切
    host_network: bool = False
    #: **恒为空** —— 宿主 socket 能逃逸到宿主
    host_socket_mounts: tuple[str, ...] = ()
    #: 宿主是否能把文件写进沙箱（X13：**必须为 False**）
    host_write_channel: bool = False

    def to_payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "branch": self.branch,
            "workspace_root": self.workspace_root,
            "limits": self.limits.to_payload(),
            "network": self.network.to_payload(),
            "mounts": list(self.mounts),
            "privileged": self.privileged,
            "host_network": self.host_network,
            "host_socket_mounts": list(self.host_socket_mounts),
            "host_write_channel": self.host_write_channel,
        }


class CommandWhitelist:
    """命令白名单。

    匹配按**前缀** —— 白名单里的 ``npm run build`` 允许 ``npm run build --foo``
    这种「同一条命令 + 其参数」的形式。

    但**拼接符一律拒绝**：``npm test && rm -rf /`` 看着像白名单命令，实际上
    是两条命令。前缀匹配会放它过 —— 那等于白名单形同虚设。因此带 shell
    元字符的命令在匹配之前就���否。
    """

    #: shell 元字符 —— 出现即拒绝（换行也算）
    SHELL_METACHARACTERS = ("&&", "||", ";", "|", "&", "`", "$(", ">", "<", "\n")

    def __init__(self, allowed: tuple[str, ...] = DEFAULT_ALLOWED_COMMANDS) -> None:
        self._allowed = tuple(allowed)

    @property
    def allowed(self) -> tuple[str, ...]:
        return self._allowed

    def allows(self, command: str) -> bool:
        normalized = command.strip()
        if any(token in normalized for token in self.SHELL_METACHARACTERS):
            return False
        for entry in self._allowed:
            if normalized == entry or normalized.startswith(f"{entry} "):
                return True
        return False

    def check(self, command: str) -> None:
        """不在白名单就抛错 —— 宿主侧的**再校验**。"""
        if not self.allows(command):
            raise CommandRejectedError(
                f"命令不在白名单内：{command}",
            )


@runtime_checkable
class CommandRunner(Protocol):
    """在沙箱内执行命令的能力（由具体的容器运行时实现）。"""

    async def exec(self, command: str, *, timeout_seconds: float) -> CommandResult: ...


class SandboxContext:
    """宿主提供给插件的 :class:`TaskContext` 实现。

    **宿主侧再校验一次命令白名单** —— 插件侧查过了，但插件代码不可信。
    """

    def __init__(
        self,
        *,
        workspace: SandboxWorkspace,
        runner: CommandRunner,
        whitelist: CommandWhitelist,
        run_id: uuid.UUID,
        allowed_endpoints: tuple[str, ...] = (),
    ) -> None:
        self.workspace = workspace
        self._runner = runner
        self._whitelist = whitelist
        self._run_id = run_id
        self._allowed_endpoints = allowed_endpoints
        self.progress: list[tuple[str, str]] = []
        self.artifacts: list[ArtifactRef] = []
        self.rejected_commands: list[str] = []

    async def run_command(self, cmd: str) -> CommandResult:
        """跑命令。白名单外的**直接拒绝**，不执行。"""
        try:
            self._whitelist.check(cmd)
        except CommandRejectedError as exc:
            self.rejected_commands.append(cmd)
            return CommandResult(command=cmd, exit_code=126, stderr=str(exc))
        return await self._runner.exec(cmd, timeout_seconds=DEFAULT_WALL_CLOCK_SECONDS)

    async def emit_progress(self, step: str, summary: str) -> None:
        self.progress.append((step, summary))

    async def append_artifact(self, kind: str, content: bytes) -> ArtifactRef:
        """追加产物。

        **产物只能由沙箱内的受限进程生成**（X13）—— 宿主这条通道只登记
        沙箱里已经落盘的文件引用，不替沙箱写文件。
        """
        ref = ArtifactRef(
            kind=kind,
            object_key=f"runs/{self._run_id}/{kind}",
            sha256="",
            size=len(content),
            produced_by_run_id=str(self._run_id),
        )
        self.artifacts.append(ref)
        return ref

    def endpoint_allowed(self, endpoint: str) -> bool:
        """白名单外的端点出不去。"""
        return endpoint in self._allowed_endpoints


class SandboxContainer:
    """一个任务一个容器实例。"""

    def __init__(
        self,
        *,
        spec: ContainerSpec,
        workspace: SandboxWorkspace,
        audit: SandboxAuditLog,
        whitelist: CommandWhitelist | None = None,
    ) -> None:
        self.spec = spec
        self.workspace = workspace
        self.audit = audit
        self.whitelist = whitelist or CommandWhitelist()

    @property
    def run_id(self) -> uuid.UUID:
        return self.workspace.run_id

    def check_escape_preconditions(self) -> None:
        """启动前自检 —— 逃逸防护缺一项就不该起容器。"""
        if self.spec.privileged:
            raise ValueError("沙箱容器不得特权")
        if self.spec.host_network:
            raise ValueError("沙箱容器不得使用 host 网络")
        if self.spec.host_socket_mounts:
            raise ValueError("沙箱容器不得挂载宿主 socket")
        if self.spec.host_write_channel:
            raise ValueError("沙箱不得存在宿主写文件的特权通道（X13）")
        if not self.spec.network.default_deny:
            raise ValueError("沙箱网络必须默认拒绝")


def build_branch_name(ticket_no: str) -> str:
    """分支名固定为 ``forgepilot/<ticket_no>``（design §2.3.2）。"""
    return f"{BRANCH_PREFIX}{ticket_no}"


__all__ = [
    "BRANCH_PREFIX",
    "DEFAULT_ALLOWED_COMMANDS",
    "DEFAULT_WALL_CLOCK_SECONDS",
    "CommandRejectedError",
    "CommandRunner",
    "CommandWhitelist",
    "ContainerSpec",
    "NetworkPolicy",
    "ResourceLimits",
    "SandboxContainer",
    "SandboxContext",
    "build_branch_name",
]
