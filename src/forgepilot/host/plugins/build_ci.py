"""构建 / CI 插件（design §3.5.2「受损工具」之一）。

**两条能力、触发时机不同**（design §3.5.2 的说明）：

- ``build``：**本地**快速构建（依赖安装 / 编译 / 类型检查）—— Agent 迭代过程中
  每改一行都要验证，跑一次远端 CI 撑不住 PERF-03 的 20min 预算
- ``ci``：**远端**流水线，跑**固定命令集**（不允许临时拼装命令）

本地命令经宿主的 ``run_command`` 执行 —— 白名单之外的命令在宿主侧被拒。
"""

from __future__ import annotations

from typing import Any

from forgepilot.host.plugins.protocols import CiCapability, TaskContext

#: 本地构建的默认命令集（design §3.5.2：依赖安装、编译、类型检查）
DEFAULT_BUILD_COMMANDS: tuple[str, ...] = ("npm ci", "npm run build", "npm run typecheck")


class BuildCiPlugin:
    """本地构建 + 远端 CI。"""

    name = "build-ci"
    provides = "build"

    def __init__(self, context: TaskContext, ci: CiCapability | None = None) -> None:
        self._context = context
        self._ci = ci

    async def invoke(self, tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "build":
            return await self._build(payload)
        if tool_name == "ci":
            return await self._trigger_ci(payload)
        return {"ok": False, "error": f"未知工具 {tool_name}"}

    async def _build(self, payload: dict[str, Any]) -> dict[str, Any]:
        commands = payload.get("commands") or list(DEFAULT_BUILD_COMMANDS)
        results: list[dict[str, Any]] = []
        for command in commands:
            result = await self._context.run_command(str(command))
            results.append(
                {
                    "command": result.command,
                    "exit_code": result.exit_code,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "timed_out": result.timed_out,
                }
            )
            if not result.ok:
                await self._context.emit_progress(
                    "build.failed", f"命令 {result.command} 失败（退出码 {result.exit_code}）"
                )
                return {
                    "ok": False,
                    "error": f"命令 {result.command} 失败",
                    "results": results,
                }
        await self._context.emit_progress("build.passed", f"本地构建通过（{len(results)} 条命令）")
        return {"ok": True, "results": results}

    async def _trigger_ci(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self._ci is None:
            return {"ok": False, "error": "未装配 CI 能力"}
        command_set = payload.get("command_set") or []
        if not command_set:
            return {"ok": False, "error": "缺少 command_set（不允许临时拼装命令）"}
        response = await self._ci.trigger_run(
            project=str(payload.get("project") or ""),
            ref=str(payload.get("ref") or ""),
            command_set=[str(item) for item in command_set],
            idempotency_key=payload.get("idempotency_key"),
        )
        await self._context.emit_progress(
            "ci.triggered", f"触发流水线（{len(command_set)} 条命令）"
        )
        body = getattr(response, "body", None)
        return {"ok": True, "response": body if body is not None else response}


__all__ = ["DEFAULT_BUILD_COMMANDS", "BuildCiPlugin"]
