"""Git 插件（design §3.5.2「受损工具」之一：分支 / commit / PR / 合入）。

**经适配器层**调用代码托管平台（design §1.4「外部系统一律经适配器」）。
适配器由宿主**注入**，插件不 import 它 —— 既不反向依赖领域层，也不绑定实现。
"""

from __future__ import annotations

from typing import Any

from forgepilot.host.plugins.protocols import GitCapability, TaskContext

#: 分支命名固定（design §2.3.2）：``forgepilot/<ticket_no>``
BRANCH_PREFIX = "forgepilot/"


class GitPlugin:
    """分支 / commit / PR。"""

    name = "git"
    provides = "git"

    def __init__(self, context: TaskContext, git: GitCapability) -> None:
        self._context = context
        self._git = git

    async def invoke(self, tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        handler = {
            "branch": self._create_branch,
            "commit": self._push_commit,
            "pr": self._create_pull_request,
        }.get(tool_name)
        if handler is None:
            return {"ok": False, "error": f"未知工具 {tool_name}"}
        return await handler(payload)

    async def _create_branch(self, payload: dict[str, Any]) -> dict[str, Any]:
        ticket_no = str(payload.get("ticket_no") or "")
        if not ticket_no:
            return {"ok": False, "error": "缺少 ticket_no"}
        branch = f"{BRANCH_PREFIX}{ticket_no}"
        response = await self._git.create_branch(
            project=str(payload.get("project") or ""),
            branch=branch,
            base_commit=str(payload.get("base_commit") or ""),
            idempotency_key=payload.get("idempotency_key"),
        )
        await self._context.emit_progress("git.branch", f"创建分支 {branch}")
        return {"ok": True, "branch": branch, "response": _body(response)}

    async def _push_commit(self, payload: dict[str, Any]) -> dict[str, Any]:
        branch = str(payload.get("branch") or "")
        actions = payload.get("actions") or []
        if not branch:
            return {"ok": False, "error": "缺少 branch"}
        response = await self._git.push_commit(
            project=str(payload.get("project") or ""),
            branch=branch,
            commit_message=str(payload.get("message") or "fix"),
            actions=list(actions),
            idempotency_key=payload.get("idempotency_key"),
        )
        await self._context.emit_progress("git.commit", f"推送 commit 到 {branch}")
        return {"ok": True, "branch": branch, "response": _body(response)}

    async def _create_pull_request(self, payload: dict[str, Any]) -> dict[str, Any]:
        source = str(payload.get("source_branch") or "")
        if not source:
            return {"ok": False, "error": "缺少 source_branch"}
        response = await self._git.create_pull_request(
            project=str(payload.get("project") or ""),
            source_branch=source,
            target_branch=str(payload.get("target_branch") or "main"),
            title=str(payload.get("title") or source),
            description=str(payload.get("description") or ""),
            idempotency_key=payload.get("idempotency_key"),
        )
        await self._context.emit_progress("git.pr", f"创建 PR（源分支 {source}）")
        return {"ok": True, "source_branch": source, "response": _body(response)}


def _body(response: Any) -> Any:
    """适配器响应 → 可 JSON 化的结构。"""
    body = getattr(response, "body", None)
    return body if body is not None else response


__all__ = ["BRANCH_PREFIX", "GitPlugin"]
