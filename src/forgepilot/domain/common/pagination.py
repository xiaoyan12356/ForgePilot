"""游标分页（design §3.1.5）。

游标是**不透明**的：调用方只能整段回传，不能解析、也不能构造。因此它编码的是
**排序键**（而不是偏移量）—— 偏移量分页在有写操作时会漏行或重行，而排序键
分页（keyset）不会。

设计要点：

- **排序键**是 ``(updated_at, id)``：``updated_at`` 单列可能重复（同一秒多条），
  补上 ``id`` 才能得到全序，游标也才唯一。
- **游标不泄露越权单据数量**：游标是「最后一个可见项的排序键」，不含任何计数，
  也不含被过滤掉的行数。
"""

from __future__ import annotations

import base64
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Generic, TypeVar

#: 默认每页条数（design §3.1.5）
DEFAULT_LIMIT = 20
#: 每页条数上限（design §3.1.5 / PERF-04）
MAX_LIMIT = 50

T = TypeVar("T")


class InvalidCursorError(ValueError):
    """游标非法（被篡改、格式不对、跨接口复用）。"""


@dataclass(frozen=True)
class Cursor:
    """一条排序键。"""

    updated_at: datetime
    id: uuid.UUID

    def encode(self) -> str:
        """编码成不透明的字符串。"""
        raw = json.dumps(
            {"u": self.updated_at.astimezone(UTC).isoformat(), "i": str(self.id)},
            separators=(",", ":"),
        ).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    @classmethod
    def decode(cls, raw: str) -> Cursor:
        """解码游标；非法则抛 :class:`InvalidCursorError`。"""
        padding = "=" * (-len(raw) % 4)
        try:
            payload = json.loads(base64.urlsafe_b64decode(raw + padding))
            updated_at = datetime.fromisoformat(str(payload["u"]))
            identifier = uuid.UUID(str(payload["i"]))
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise InvalidCursorError("游标非法") from exc
        if updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=UTC)
        return cls(updated_at=updated_at, id=identifier)


@dataclass(frozen=True)
class Page(Generic[T]):
    """一页结果。"""

    items: list[T]
    next_cursor: str | None = None
    has_more: bool = False

    def to_payload(self) -> dict[str, Any]:
        """design §3.1.5 的分页体。"""
        return {
            "items": list(self.items),
            "next_cursor": self.next_cursor,
            "has_more": self.has_more,
        }
