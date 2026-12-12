"""沙箱写操作审计（design §5.3「文件写」/ AC-14）。

**每一次文件写都必须留痕。** AC-14（仅重跑验证）靠这条审计日志断言
「这次运行没有产生任何写操作」—— 因此日志要能回答**否定**的问题：
「某次运行有没有写过文件」，而不只是「写了哪些」。

日志是**追加**的：审计记录本身不可改写，否则「没写过」就成了不可证伪的说法。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

#: 写操作类型
WRITE_CREATE = "create"
WRITE_MODIFY = "modify"
WRITE_DELETE = "delete"


@dataclass(frozen=True)
class WriteAuditEntry:
    """一条写操作记录。"""

    run_id: uuid.UUID
    path: str
    operation: str
    bytes_written: int = 0
    actor: str = "sandbox"
    recorded_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    detail: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "path": self.path,
            "operation": self.operation,
            "bytes_written": self.bytes_written,
            "actor": self.actor,
            "recorded_at": self.recorded_at.isoformat(),
            "detail": dict(self.detail),
        }


class SandboxAuditLog:
    """沙箱写操作审计日志。

    追加写、只读查。**不提供删除或修改接口** —— 审计记录一旦能被改，
    「这次运行没有写操作」就成了一句没人能验证的话。
    """

    def __init__(self) -> None:
        self._entries: list[WriteAuditEntry] = []

    def record(
        self,
        *,
        run_id: uuid.UUID,
        path: str,
        operation: str,
        bytes_written: int = 0,
        actor: str = "sandbox",
        **detail: Any,
    ) -> WriteAuditEntry:
        """记一条写操作。"""
        entry = WriteAuditEntry(
            run_id=run_id,
            path=path,
            operation=operation,
            bytes_written=bytes_written,
            actor=actor,
            detail=dict(detail),
        )
        self._entries.append(entry)
        return entry

    def entries_for(self, run_id: uuid.UUID) -> list[WriteAuditEntry]:
        """某次运行的全部写操作。"""
        return [entry for entry in self._entries if entry.run_id == run_id]

    def has_writes(self, run_id: uuid.UUID) -> bool:
        """这次运行**有没有**写过文件。

        AC-14 断言的就是这个 —— 空列表意味着「无写操作」。
        """
        return any(entry.run_id == run_id for entry in self._entries)

    def write_count(self, run_id: uuid.UUID) -> int:
        return len(self.entries_for(run_id))

    @property
    def entries(self) -> list[WriteAuditEntry]:
        return list(self._entries)

    def to_json(self) -> str:
        """整本日志的 JSON 表示（导出用）。"""
        return json.dumps(
            [entry.to_payload() for entry in self._entries],
            ensure_ascii=False,
        )


__all__ = [
    "WRITE_CREATE",
    "WRITE_DELETE",
    "WRITE_MODIFY",
    "SandboxAuditLog",
    "WriteAuditEntry",
]
