"""Task 23 验收：任务沙箱与工作区审计。

对应 tasks-v1.md「Task 23」的 8 条验收标准：

1. 每个任务一个容器实例，只挂目标仓库的干净副本，分支名为 ``forgepilot/<ticket_no>``
2. 容器网络默认拒绝，仅白名单端点可出网
3. ``run_command`` 对白名单外的命令返回拒绝，且在宿主侧**再校验一次**
4. 容器设置 CPU / 内存 / 磁盘配额与墙钟超时（默认 30min）
5. 容器非特权、无 host 网络、无宿主 socket 挂载
6. 沙箱内**不存在**宿主写文件的特权通道
7. 所有文件写操作写入沙箱审计日志，日志可查询到「某次运行无写操作」这一事实
8. 检测到工作区脏时任务转入「暂停中」并提示，不覆盖人的改动
"""

from __future__ import annotations

import uuid

import pytest

from forgepilot.host.plugins.protocols import CommandResult
from forgepilot.host.sandbox.audit import WRITE_CREATE, WRITE_MODIFY, SandboxAuditLog
from forgepilot.host.sandbox.container import (
    BRANCH_PREFIX,
    DEFAULT_WALL_CLOCK_SECONDS,
    CommandRejectedError,
    CommandWhitelist,
    ContainerSpec,
    NetworkPolicy,
    ResourceLimits,
    SandboxContainer,
    SandboxContext,
    build_branch_name,
)
from forgepilot.host.sandbox.workspace import (
    DirtyWorkspaceError,
    SandboxWorkspace,
    WorkspaceCleanlinessChecker,
    WorkspacePathError,
    assert_clean,
    assert_mount_allowed,
)


class FakeRunner:
    """假命令执行器。"""

    def __init__(self) -> None:
        self.executed: list[str] = []

    async def exec(self, command: str, *, timeout_seconds: float) -> object:
        self.executed.append(command)
        return CommandResult(command=command, exit_code=0, stdout="ok")


def _container(
    *,
    files: dict[str, str] | None = None,
    allowed_commands: tuple[str, ...] = ("npm test",),
) -> tuple[SandboxContainer, SandboxContext, SandboxAuditLog, FakeRunner]:
    run_id = uuid.uuid4()
    audit = SandboxAuditLog()
    workspace = SandboxWorkspace(
        root="/workspace/repo", run_id=run_id, audit=audit, files=files or {}
    )
    spec = ContainerSpec(
        name="forgepilot-sandbox",
        branch=build_branch_name("FP-1048"),
        workspace_root=workspace.root,
        mounts=("/workspace/repo",),
        network=NetworkPolicy(allowed_endpoints=("git.internal",)),
    )
    runner = FakeRunner()
    context = SandboxContext(
        workspace=workspace,
        runner=runner,  # type: ignore[arg-type]
        whitelist=CommandWhitelist(allowed_commands),
        run_id=run_id,
        allowed_endpoints=("git.internal",),
    )
    container = SandboxContainer(
        spec=spec, workspace=workspace, audit=audit, whitelist=CommandWhitelist(allowed_commands)
    )
    return container, context, audit, runner


# ---------------------------------------------------------------------------
# 验收标准 1：每个任务一个容器，只挂目标仓库副本，分支名固定
# ---------------------------------------------------------------------------
def test_branch_name_is_fixed() -> None:
    assert build_branch_name("FP-1048") == f"{BRANCH_PREFIX}FP-1048"


def test_container_mounts_only_the_target_repo() -> None:
    container, _, _, _ = _container()
    assert container.spec.mounts == ("/workspace/repo",)
    assert container.spec.workspace_root == "/workspace/repo"


def test_each_task_gets_its_own_container() -> None:
    first, _, _, _ = _container()
    second, _, _, _ = _container()
    assert first.run_id != second.run_id


def test_host_sensitive_paths_cannot_be_mounted() -> None:
    for path in ("/", "/etc", "/etc/shadow", "/var/run/docker.sock", "/root"):
        with pytest.raises(WorkspacePathError):
            assert_mount_allowed(path)


def test_container_workspace_mount_is_allowed() -> None:
    """容器自己的工作区不是宿主路径 —— 挡掉它就没法干活了。"""
    assert_mount_allowed("/workspace/repo")


# ---------------------------------------------------------------------------
# 验收标准 2：网络默认拒绝
# ---------------------------------------------------------------------------
def test_network_denies_by_default() -> None:
    policy = NetworkPolicy()
    assert policy.default_deny is True
    assert policy.allows("anything.example.com") is False


def test_only_whitelisted_endpoints_can_reach_out() -> None:
    policy = NetworkPolicy(allowed_endpoints=("git.internal",))
    assert policy.allows("git.internal") is True
    assert policy.allows("evil.example.com") is False


async def test_sandbox_context_blocks_non_whitelisted_endpoints() -> None:
    _, context, _, _ = _container()
    assert context.endpoint_allowed("git.internal") is True
    assert context.endpoint_allowed("evil.example.com") is False


# ---------------------------------------------------------------------------
# 验收标准 3：run_command 白名单外拒绝 + 宿主侧再校验
# ---------------------------------------------------------------------------
async def test_command_outside_whitelist_is_rejected() -> None:
    _, context, _, runner = _container()

    result = await context.run_command("rm -rf /")

    assert result.exit_code == 126
    assert runner.executed == [], "被拒的命令不得执行"
    assert "rm -rf /" in context.rejected_commands


async def test_whitelisted_command_runs() -> None:
    _, context, _, runner = _container()

    result = await context.run_command("npm test")

    assert result.exit_code == 0
    assert runner.executed == ["npm test"]


async def test_whitelist_allows_arguments_but_not_chaining() -> None:
    """``npm test --watch`` 允许；``npm test && rm -rf /`` 不允许。"""
    whitelist = CommandWhitelist(("npm test",))

    assert whitelist.allows("npm test --watch") is True
    assert whitelist.allows("npm test && rm -rf /") is False
    assert whitelist.allows("npm test;rm -rf /") is False


def test_whitelist_check_raises() -> None:
    with pytest.raises(CommandRejectedError):
        CommandWhitelist(("npm test",)).check("curl evil.example.com")


async def test_host_revalidates_even_if_the_plugin_did_not() -> None:
    """插件不可信 —— 宿主侧必须自己把关。"""
    _, context, _, runner = _container(allowed_commands=("npm test",))

    # 模拟一个不查白名单就直接调 run_command 的插件
    result = await context.run_command("npm publish --tag latest")

    assert result.exit_code == 126
    assert runner.executed == []


# ---------------------------------------------------------------------------
# 验收标准 4：资源配额与墙钟超时
# ---------------------------------------------------------------------------
def test_resource_limits_are_set() -> None:
    limits = ResourceLimits()
    assert limits.cpu_cores > 0
    assert limits.memory_mb > 0
    assert limits.disk_mb > 0
    assert limits.wall_clock_seconds == DEFAULT_WALL_CLOCK_SECONDS == 30 * 60


def test_container_spec_carries_the_limits() -> None:
    container, _, _, _ = _container()
    payload = container.spec.to_payload()
    assert payload["limits"]["wall_clock_seconds"] == 1800
    assert payload["limits"]["cpu_cores"] > 0


# ---------------------------------------------------------------------------
# 验收标准 5：逃逸防护
# ---------------------------------------------------------------------------
def test_container_is_not_privileged() -> None:
    container, _, _, _ = _container()
    assert container.spec.privileged is False
    assert container.spec.host_network is False
    assert container.spec.host_socket_mounts == ()


def test_escape_preconditions_pass_for_a_safe_spec() -> None:
    container, _, _, _ = _container()
    container.check_escape_preconditions()  # 不抛错


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("privileged", True),
        ("host_network", True),
        ("host_socket_mounts", ("/var/run/docker.sock",)),
        ("host_write_channel", True),
    ],
)
def test_unsafe_specs_are_refused(field: str, value: object) -> None:
    container, _, _, _ = _container()
    unsafe = ContainerSpec(
        name="x",
        branch="forgepilot/FP-1",
        workspace_root="/workspace/repo",
        **{field: value},  # type: ignore[arg-type]
    )
    container.spec = unsafe
    with pytest.raises(ValueError, match=r"不得|必须默认拒绝"):
        container.check_escape_preconditions()


def test_network_must_default_deny() -> None:
    container, _, _, _ = _container()
    container.spec = ContainerSpec(
        name="x",
        branch="forgepilot/FP-1",
        workspace_root="/workspace/repo",
        network=NetworkPolicy(default_deny=False),
    )
    with pytest.raises(ValueError, match=r"不得|必须默认拒绝"):
        container.check_escape_preconditions()


# ---------------------------------------------------------------------------
# 验收标准 6：不存在宿主写文件的特权通道
# ---------------------------------------------------------------------------
def test_spec_has_no_host_write_channel() -> None:
    container, _, _, _ = _container()
    assert container.spec.host_write_channel is False


async def test_artifacts_are_registered_not_written_by_the_host() -> None:
    """宿主这条通道只登记沙箱里已落盘的引用，不替沙箱写文件。"""
    _, context, audit, _ = _container()

    ref = await context.append_artifact("diff", b"diff --git a b")

    assert ref.produced_by_run_id == str(context.workspace.run_id)
    assert context.artifacts == [ref]
    # 产物登记**不是**工作区写操作
    assert audit.has_writes(context.workspace.run_id) is False


# ---------------------------------------------------------------------------
# 验收标准 7：写操作全部进审计日志
# ---------------------------------------------------------------------------
async def test_writes_are_audited() -> None:
    _, context, audit, _ = _container(files={"a.ts": "x"})

    await context.workspace.write("b.ts", "content")

    entries = audit.entries_for(context.workspace.run_id)
    assert len(entries) == 1
    assert entries[0].path == "b.ts"
    assert entries[0].operation == WRITE_CREATE


async def test_modify_and_delete_are_distinguished() -> None:
    _, context, audit, _ = _container(files={"a.ts": "x"})

    await context.workspace.write("a.ts", "y")
    await context.workspace.delete("a.ts")

    operations = [entry.operation for entry in audit.entries_for(context.workspace.run_id)]
    assert operations == [WRITE_MODIFY, "delete"]


async def test_audit_can_answer_that_a_run_had_no_writes() -> None:
    """AC-14 靠这个断言「无写操作」。"""
    _, context, audit, _ = _container()
    run_id = context.workspace.run_id

    assert audit.has_writes(run_id) is False
    assert audit.entries_for(run_id) == []
    assert audit.write_count(run_id) == 0


async def test_audit_is_append_only() -> None:
    """审计记录不可改写 —— 否则「没写过」就不可证伪。"""
    _, context, audit, _ = _container()

    await context.workspace.write("a.ts", "x")
    await context.workspace.write("b.ts", "y")

    assert audit.write_count(context.workspace.run_id) == 2
    assert not hasattr(audit, "delete_entry")


async def test_workspace_cannot_escape_its_root() -> None:
    _, context, _, _ = _container()

    with pytest.raises(WorkspacePathError):
        await context.workspace.write("../../etc/passwd", "x")


# ---------------------------------------------------------------------------
# 验收标准 8：工作区脏 → 暂停，不覆盖人的改动
# ---------------------------------------------------------------------------
def test_dirty_workspace_is_detected() -> None:
    checker = WorkspaceCleanlinessChecker({"a.ts": "原"})
    checker.snapshot({"a.ts": "原"})

    assert checker.is_dirty({"a.ts": "原"}) is False
    assert checker.detect({"a.ts": "被人改了"}) == ["a.ts"]
    assert checker.detect({"a.ts": "原", "b.ts": "新加的"}) == ["b.ts"]
    assert checker.detect({}) == ["a.ts"]


def test_dirty_workspace_raises_to_pause_the_task() -> None:
    checker = WorkspaceCleanlinessChecker()
    checker.snapshot({"a.ts": "原"})

    with pytest.raises(DirtyWorkspaceError) as exc_info:
        assert_clean({"a.ts": "被人改了"}, checker)

    assert "暂停" in str(exc_info.value)


def test_clean_workspace_does_not_raise() -> None:
    checker = WorkspaceCleanlinessChecker()
    checker.snapshot({"a.ts": "原"})

    assert_clean({"a.ts": "原"}, checker)
