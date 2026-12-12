"""Agent Loop 的四步（design §1.4.2 修复与验证链路）。

四步固定顺序，**不可调换**：

============  ==================================================
步骤          做什么
============  ==================================================
定位原因      找到缺陷的根因位置（代码位置 / 影响面）
修改代码      产出改动（写进沙箱工作区）
修复验证      跑**必跑用例**，确认缺陷被修好
回扫验证      扫**周边**，确认没把别的地方弄坏
============  ==================================================

顺序的语义：先定位再改，避免盲改；先修好再回扫，避免「改完就交」——
回扫的产出（改到的函数签名集合）是意见启发式判定的输入。

每一步都**只经插件边界**触达外部（:class:`TaskContext`），宿主自己不碰网络、
不碰文件系统（design §3.5.2）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from forgepilot.host.plugins.protocols import CommandResult, TaskContext

logger = logging.getLogger(__name__)

#: 四步的步骤名（design §4.2.3 的 ``tasks.current_step`` 取值）
STEP_LOCATE = "定位原因"
STEP_MODIFY = "修改代码"
STEP_FIX_VERIFY = "修复验证"
STEP_RESCAN = "回扫验证"

#: 四步的固定顺序
STEP_SEQUENCE: tuple[str, ...] = (STEP_LOCATE, STEP_MODIFY, STEP_FIX_VERIFY, STEP_RESCAN)


@dataclass(frozen=True)
class StepOutcome:
    """一步的执行结果。"""

    step: str
    ok: bool
    summary: str = ""
    #: 本步触及到的**函数签名**（回扫步产出）—— 意见启发式判定的输入
    changed_signatures: tuple[str, ...] = ()
    #: 本步产出的改动摘要（修改代码步产出）
    changed_files: tuple[str, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "step": self.step,
            "ok": self.ok,
            "summary": self.summary,
        }
        if self.changed_signatures:
            payload["changed_signatures"] = list(self.changed_signatures)
        if self.changed_files:
            payload["changed_files"] = list(self.changed_files)
        if self.detail:
            payload["detail"] = dict(self.detail)
        return payload


@dataclass(frozen=True)
class StepContext:
    """一步执行所需的输入。"""

    ticket_no: str
    round_no: int
    task_id: str | None = None
    #: 工单正文 / 四要素等本轮任务描述
    task_description: str = ""
    #: 上一轮产出的 commit（返修时是基线）
    base_commit: str | None = None
    #: 必跑用例的命令（修复验证步用）
    must_pass_commands: tuple[str, ...] = ()
    #: 回归扫描的命令（回扫验证步用）
    regression_commands: tuple[str, ...] = ()
    #: 缺陷复现命令（原 Bug 复现用）
    reproduce_command: str | None = None
    #: 定位阶段的检索关键字
    search_query: str = ""
    #: 修改代码步要执行的命令（改动由沙箱内的受限进程完成）
    detail_commands: tuple[str, ...] = ()
    #: 附加上下文（意见注入的文本等）
    extra_context: str = ""


class StepRunner:
    """四步的执行器。

    步骤的实际动作（检索 / 改代码 / 跑命令）**全部经插件边界**。
    宿主侧只负责编排顺序、发进度、汇总结果。
    """

    def __init__(self, context: TaskContext) -> None:
        self._context = context

    async def locate(self, ctx: StepContext) -> StepOutcome:
        """定位原因：在工作区里检索可疑位置。

        检索用 ``code-search`` 插件的能力形状（``workspace`` 读文件）。
        """
        query = ctx.search_query
        hits: list[dict[str, Any]] = []
        if query:
            for path in await self._context.workspace.list_files(""):
                try:
                    file = await self._context.workspace.read(path)
                except Exception as exc:  # 单个文件读不了不影响定位
                    logger.warning("读取文件失败：%s（%s）", path, exc)
                    continue
                for line_no, line in enumerate(file.content.splitlines(), start=1):
                    if query in line:
                        hits.append({"path": path, "line": line_no, "text": line.strip()})
        summary = f"定位到 {len(hits)} 处可疑位置" if query else "未提供检索关键字"
        return StepOutcome(
            step=STEP_LOCATE,
            ok=True,
            summary=summary,
            detail={"query": query, "hits": hits},
        )

    async def modify(self, ctx: StepContext) -> StepOutcome:
        """修改代码：产出改动。

        改动由沙箱内的受限进程写进工作区；宿主**不替沙箱写文件**（X13），
        因此这里只是跑约定的改动命令并汇总结果。

        改动命令从 ``detail["commands"]`` 取 —— 步骤编排时按轮次装配，
        不在 StepContext 里另开一个字段，避免「命令集有两个来源」。
        """
        commands = tuple(str(item) for item in (ctx.detail_commands or ()))
        results = await self._run_all(commands)
        failed = [item["command"] for item in results if not item["ok"]]
        if failed:
            return StepOutcome(
                step=STEP_MODIFY,
                ok=False,
                summary=f"改动命令失败：{'、'.join(failed)}",
                detail={"results": results},
            )
        files = await self._context.workspace.list_files("")
        return StepOutcome(
            step=STEP_MODIFY,
            ok=True,
            summary=f"本轮改动涉及 {len(files)} 个文件",
            changed_files=tuple(files),
            detail={"results": results},
        )

    async def fix_verify(self, ctx: StepContext) -> StepOutcome:
        """修复验证：跑**必跑用例**，确认缺陷被修好。

        必跑用例一条不过即判失败 —— 「修复验证」的意义就是确认缺陷真的修好了，
        不是「跑过就算」。
        """
        if ctx.reproduce_command:
            reproduce = await self._context.run_command(ctx.reproduce_command)
            if not reproduce.ok:
                return StepOutcome(
                    step=STEP_FIX_VERIFY,
                    ok=False,
                    summary="原缺陷仍可复现",
                    detail={"command": ctx.reproduce_command, "exit_code": reproduce.exit_code},
                )
        results = await self._run_all(ctx.must_pass_commands)
        failed = [item["command"] for item in results if not item["ok"]]
        return StepOutcome(
            step=STEP_FIX_VERIFY,
            ok=not failed,
            summary="必跑用例全部通过" if not failed else f"必跑用例未通过：{'、'.join(failed)}",
            detail={"results": results},
        )

    async def rescan(self, ctx: StepContext) -> StepOutcome:
        """回扫验证：扫周边，确认没把别的地方弄坏。

        产出**改到的函数签名集合** —— 这是意见启发式判定的输入。
        """
        results = await self._run_all(ctx.regression_commands)
        failed = [item["command"] for item in results if not item["ok"]]
        signatures = await self._collect_signatures()
        return StepOutcome(
            step=STEP_RESCAN,
            ok=not failed,
            summary="回归扫描通过" if not failed else f"回归扫描发现失败：{'、'.join(failed)}",
            changed_signatures=signatures,
            detail={"results": results},
        )

    # -- 内部 ----------------------------------------------------------------
    async def _run_all(self, commands: tuple[str, ...]) -> list[dict[str, Any]]:
        """跑一组命令，逐条记结果。"""
        results: list[dict[str, Any]] = []
        for command in commands:
            result: CommandResult = await self._context.run_command(command)
            results.append(
                {
                    "command": command,
                    "ok": result.ok,
                    "exit_code": result.exit_code,
                    "output": (result.stderr or result.stdout)[:2000],
                }
            )
        return results

    async def _collect_signatures(self) -> tuple[str, ...]:
        """从工作区里收集被改动的函数签名。

        只收集**看起来像函数定义**的行 —— 目的是给意见锚点做上下文比对，
        不是要做一个完整的语法分析。
        """
        signatures: list[str] = []
        for path in await self._context.workspace.list_files(""):
            try:
                file = await self._context.workspace.read(path)
            except Exception as exc:
                logger.warning("读取文件失败：%s（%s）", path, exc)
                continue
            for line in file.content.splitlines():
                stripped = line.strip()
                if _looks_like_signature(stripped) and stripped not in signatures:
                    signatures.append(stripped)
        return tuple(signatures)


def _looks_like_signature(line: str) -> bool:
    """这一行看起来像函数 / 方法定义吗。"""
    if not line or line.startswith(("#", "//", "*", "/*")):
        return False
    if "(" not in line or ")" not in line:
        return False
    for prefix in ("def ", "async def ", "func ", "fn ", "public ", "private ", "class "):
        if line.startswith(prefix):
            return True
    # Java / C# / TS 风格的声明行：``Type name(...)`` 或 ``name(...) {``
    head = line.split("(", 1)[0].strip()
    return bool(head) and (" " in head or head.endswith(")"))


__all__ = [
    "STEP_FIX_VERIFY",
    "STEP_LOCATE",
    "STEP_MODIFY",
    "STEP_RESCAN",
    "STEP_SEQUENCE",
    "StepContext",
    "StepOutcome",
    "StepRunner",
]
