"""分页参数与响应封装（design §3.1.5 / §3.1.6）。

两件事：

1. **参数校验**：``limit`` 默认 20、上限 50，超限返回 400；游标非法返回 400。
2. **响应封装**：所有响应是 ``{"data": ..., "meta": {...}}``（design §3.1.6）。
   ``meta`` 带 trace_id 与服务端时间，前端据此关联一次请求。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from forgepilot.common.trace import current_trace_id
from forgepilot.domain.common.pagination import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    Cursor,
    InvalidCursorError,
    Page,
)


class InvalidPaginationError(ValueError):
    """分页参数非法。"""


def resolve_limit(raw: int | None) -> int:
    """校验 ``limit``：默认 20、上限 50，超限报错。"""
    if raw is None:
        return DEFAULT_LIMIT
    if raw < 1:
        raise InvalidPaginationError("limit 必须大于 0")
    if raw > MAX_LIMIT:
        raise InvalidPaginationError(f"limit 上限为 {MAX_LIMIT}")
    return raw


def parse_cursor(raw: str | None) -> Cursor | None:
    """解析游标；非法则报错。"""
    if not raw:
        return None
    try:
        return Cursor.decode(raw)
    except InvalidCursorError as exc:
        raise InvalidPaginationError("游标非法") from exc


def envelope(data: Any) -> dict[str, Any]:
    """design §3.1.6 的响应封装。"""
    return {
        "data": data,
        "meta": {
            "trace_id": current_trace_id(),
            "served_at": datetime.now(UTC).isoformat(),
        },
    }


def page_payload(page: Page[Any]) -> dict[str, Any]:
    """分页体（design §3.1.5）。"""
    return page.to_payload()


__all__ = [
    "DEFAULT_LIMIT",
    "MAX_LIMIT",
    "InvalidPaginationError",
    "envelope",
    "page_payload",
    "parse_cursor",
    "resolve_limit",
]
