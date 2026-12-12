"""代码检索插件（design §3.5.2「受损工具」之一：代码检索 / 上下文召回）。

只依赖 :class:`TaskContext` —— 读文件走 ``workspace``，不碰文件系统、不碰领域层。
"""

from __future__ import annotations

import logging
from typing import Any

from forgepilot.host.plugins.protocols import TaskContext

logger = logging.getLogger(__name__)

#: 单次检索返回的最大匹配数 —— 上下文有预算，不能一次灌爆
MAX_MATCHES = 50


class CodeSearchPlugin:
    """按关键字 / 正则在工作区里检索代码。"""

    name = "code-search"
    #: 本插件提供的工具名
    provides = "search"

    def __init__(self, context: TaskContext) -> None:
        self._context = context

    async def invoke(self, tool_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        if tool_name != "search":
            return {"ok": False, "error": f"未知工具 {tool_name}"}
        query = str(payload.get("query") or "")
        if not query:
            return {"ok": False, "error": "缺少 query"}
        path = str(payload.get("path") or "")
        limit = int(payload.get("limit") or MAX_MATCHES)

        matches: list[dict[str, Any]] = []
        for file_path in await self._context.workspace.list_files(path):
            try:
                file = await self._context.workspace.read(file_path)
            except Exception as exc:  # 单个文件读不了不影响整体检索
                logger.warning("读取文件失败：%s（%s）", file_path, exc)
                continue
            for line_no, line in enumerate(file.content.splitlines(), start=1):
                if query in line:
                    matches.append({"path": file_path, "line": line_no, "text": line.strip()})
                    if len(matches) >= limit:
                        break
            if len(matches) >= limit:
                break

        await self._context.emit_progress("code_search", f"检索「{query}」命中 {len(matches)} 处")
        return {"ok": True, "query": query, "matches": matches, "count": len(matches)}


__all__ = ["MAX_MATCHES", "CodeSearchPlugin"]
