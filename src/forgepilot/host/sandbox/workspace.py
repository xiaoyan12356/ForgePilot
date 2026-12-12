"""受限工作区（design §5.3「工作区」/ ADR-007）。

三条约束：

1. **只挂载目标仓库的干净副本** —— 不挂宿主敏感路径。工作区根目录由容器
   决定，宿主侧只能通过 :class:`SandboxWorkspace` 触达它里面的文件。
2. **写操作全部留痕** —— 每次写都进审计日志（AC-14 靠它断言「无写操作」）。
3. **路径不能逃出工作区** —— ``../`` 之类的路径必须被挡住，否则受限工作区
   就能写到工作区外面去。
"""

from __future__ import annotations

import posixpath
import uuid

from forgepilot.host.plugins.protocols import WorkspaceFile
from forgepilot.host.sandbox.audit import (
    WRITE_CREATE,
    WRITE_DELETE,
    WRITE_MODIFY,
    SandboxAuditLog,
)

#: 宿主敏感路径 —— **绝不**挂进工作区
FORBIDDEN_MOUNTS = (
    "/",
    "/etc",
    "/root",
    "/home",
    "/var/run/docker.sock",
    "/proc",
    "/sys",
)


class WorkspacePathError(ValueError):
    """路径越界 —— 试图写到工作区之外。"""


class SandboxWorkspace:
    """沙箱内的受限工作区。"""

    def __init__(
        self,
        *,
        root: str,
        run_id: uuid.UUID,
        audit: SandboxAuditLog,
        files: dict[str, str] | None = None,
    ) -> None:
        self.root = root
        self.run_id = run_id
        self._audit = audit
        self._files: dict[str, str] = dict(files or {})

    # -- 路径 ---------------------------------------------------------------
    def _resolve(self, path: str) -> str:
        """把相对路径解析成工作区内的相对路径，越界即报错。

        必须**先归一化**再判前缀：``PurePosixPath`` 不折叠 ``..``，
        ``/workspace/repo/../../etc/passwd`` 的 parts 前缀仍然是工作区根 ——
        不归一化就等于没拦。
        """
        normalized = posixpath.normpath(posixpath.join(self.root, path))
        if normalized == self.root:
            return ""
        root_prefix = self.root.rstrip("/") + "/"
        if not normalized.startswith(root_prefix):
            raise WorkspacePathError(f"路径越出工作区：{path}")
        return normalized[len(root_prefix) :]

    # -- 读 -----------------------------------------------------------------
    async def read(self, path: str) -> WorkspaceFile:
        key = self._resolve(path)
        if key not in self._files:
            raise FileNotFoundError(path)
        return WorkspaceFile(path=key, content=self._files[key])

    async def list_files(self, path: str = "") -> list[str]:
        if not path:
            return sorted(self._files)
        prefix = self._resolve(path)
        return sorted(key for key in self._files if key.startswith(f"{prefix}/"))

    # -- 写 -----------------------------------------------------------------
    async def write(self, path: str, content: str) -> None:
        """写文件并留痕。"""
        key = self._resolve(path)
        existed = key in self._files
        self._files[key] = content
        self._audit.record(
            run_id=self.run_id,
            path=key,
            operation=WRITE_MODIFY if existed else WRITE_CREATE,
            bytes_written=len(content.encode("utf-8")),
        )

    async def delete(self, path: str) -> None:
        """删文件并留痕。"""
        key = self._resolve(path)
        if key in self._files:
            del self._files[key]
        self._audit.record(
            run_id=self.run_id,
            path=key,
            operation=WRITE_DELETE,
            bytes_written=0,
        )

    @property
    def files(self) -> dict[str, str]:
        return dict(self._files)


class DirtyWorkspaceError(RuntimeError):
    """工作区脏了 —— 有人手改了同一分支（EDGE-10）。

    **不覆盖人的改动**：任务转「暂停中」并提示，而不是继续改。
    """


class WorkspaceCleanlinessChecker:
    """脏工作区检测。

    判据：工作区里存在**不属于本次任务**的改动。基线快照由任务开始时
    拍下，之后出现的差异就是别人的改动。
    """

    def __init__(self, baseline: dict[str, str] | None = None) -> None:
        self._baseline = dict(baseline or {})

    def snapshot(self, files: dict[str, str]) -> None:
        """拍基线。"""
        self._baseline = dict(files)

    def detect(self, files: dict[str, str]) -> list[str]:
        """返回「不是我们改的」那些文件路径。

        - 基线里有、现在没了 → 被人删了
        - 基线里没有、现在有了 → 被人加了
        - 两边都有但内容不同 → 被人改了
        """
        dirty: list[str] = []
        for path, content in files.items():
            if path not in self._baseline or self._baseline[path] != content:
                dirty.append(path)
        for path in self._baseline:
            if path not in files:
                dirty.append(path)
        return sorted(dirty)

    def is_dirty(self, files: dict[str, str]) -> bool:
        return bool(self.detect(files))


def assert_clean(files: dict[str, str], checker: WorkspaceCleanlinessChecker) -> None:
    """工作区脏了就抛错 —— 上层据此把任务转「暂停中」。"""
    dirty = checker.detect(files)
    if dirty:
        raise DirtyWorkspaceError(f"工作区被改动过，已暂停：{'、'.join(dirty[:5])}")


def assert_mount_allowed(mount: str) -> None:
    """挂载点不能碰宿主敏感路径。

    判据是「**落在**敏感路径之内」—— ``/etc/passwd`` 与 ``/etc`` 同样危险，
    只挡住后者等于没挡。容器自己的工作区（``/workspace/...``）不在此列。
    """
    normalized = posixpath.normpath(mount)
    for forbidden in FORBIDDEN_MOUNTS:
        if normalized == forbidden:
            raise WorkspacePathError(f"不允许挂载宿主路径：{mount}")
        if forbidden == "/":
            # 挂宿主根目录本身才危险；它**下面**的路径是容器自己的目录
            continue
        if normalized.startswith(forbidden.rstrip("/") + "/"):
            raise WorkspacePathError(f"不允许挂载宿主路径：{mount}")


__all__ = [
    "FORBIDDEN_MOUNTS",
    "DirtyWorkspaceError",
    "SandboxWorkspace",
    "WorkspaceCleanlinessChecker",
    "WorkspacePathError",
    "assert_clean",
    "assert_mount_allowed",
]
