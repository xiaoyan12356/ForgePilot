"""验收扫描（design §1.1 ④ 宿主层：验收门槛）。

扫描在**指定 commit** 上跑固定命令集，返回**结构化结果** —— 「通过 / 不通过」
之外还要有：跑了哪些检查、每项的结果、失败在哪。

两条硬约束：

1. **只经插件边界调外部** —— 扫描跑的命令走 :class:`TaskContext` 的
   ``run_command``，Harness 自己不碰网络、不碰文件系统。
2. **不写工单** —— Harness 只产出结果，怎么落库由上层决定。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from forgepilot.host.plugins.protocols import TaskContext

#: 默认验收命令集（固定，不允许临时拼装 —— 与 CI 插件同一条纪律）
DEFAULT_ACCEPTANCE_COMMANDS: tuple[str, ...] = ("npm test",)

#: 单条检查的结论
CHECK_PASSED = "PASSED"
CHECK_FAILED = "FAILED"
CHECK_ERRORED = "ERRORED"


@dataclass(frozen=True)
class AcceptanceCheck:
    """一项检查的结果。"""

    name: str
    status: str
    exit_code: int = 0
    output: str = ""
    duration_seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status == CHECK_PASSED

    def to_payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "exit_code": self.exit_code,
            "duration_seconds": round(self.duration_seconds, 3),
        }


@dataclass(frozen=True)
class AcceptanceResult:
    """一次验收扫描的结构化结果。"""

    commit_sha: str
    passed: bool
    checks: tuple[AcceptanceCheck, ...] = ()
    error: str = ""

    @property
    def summary(self) -> str:
        if self.error:
            return f"验收扫描未能完成：{self.error}"
        failed = [check.name for check in self.checks if not check.ok]
        if not failed:
            return f"验收通过（{len(self.checks)} 项检查）"
        return f"验收未通过：{'、'.join(failed)}"

    def to_payload(self) -> dict[str, Any]:
        return {
            "commit_sha": self.commit_sha,
            "passed": self.passed,
            "summary": self.summary,
            "checks": [check.to_payload() for check in self.checks],
            "error": self.error,
        }


class AcceptanceScanner:
    """在指定 commit 上跑验收命令集。"""

    def __init__(
        self,
        context: TaskContext,
        *,
        commands: tuple[str, ...] = DEFAULT_ACCEPTANCE_COMMANDS,
        clock: Any = None,
    ) -> None:
        self._context = context
        self._commands = commands
        self._clock = clock

    async def scan(self, commit_sha: str) -> AcceptanceResult:
        """在 ``commit_sha`` 上跑一遍验收。

        **一条命令失败即停** —— 后面几条在已经失败的前提下没有信息量。
        """
        checks: list[AcceptanceCheck] = []
        for command in self._commands:
            started = self._now()
            result = await self._context.run_command(command)
            duration = self._now() - started
            status = CHECK_PASSED if result.ok else CHECK_FAILED
            checks.append(
                AcceptanceCheck(
                    name=command,
                    status=status,
                    exit_code=result.exit_code,
                    output=(result.stderr or result.stdout)[:2000],
                    duration_seconds=duration,
                )
            )
            if not result.ok:
                break

        return AcceptanceResult(
            commit_sha=commit_sha,
            passed=all(check.ok for check in checks) and bool(checks),
            checks=tuple(checks),
        )

    def _now(self) -> float:
        if self._clock is not None:
            return float(self._clock())
        import time

        return time.monotonic()


__all__ = [
    "CHECK_ERRORED",
    "CHECK_FAILED",
    "CHECK_PASSED",
    "DEFAULT_ACCEPTANCE_COMMANDS",
    "AcceptanceCheck",
    "AcceptanceResult",
    "AcceptanceScanner",
]
