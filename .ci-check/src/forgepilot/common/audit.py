"""写操作审计（design §5.5）。

规则：

- **只记写操作**，以及**越权尝试**（``result = denied``）。读操作不记全量 —— 量太大。
- 审计内容里的凭据字段一律脱敏（design §5.2），正文只记 ID 与摘要，不记工单正文全文。
- ``request_id`` 与 ``trace_id`` 都落库，方便从一条工单状态反查是谁发起的。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import AuditLog
from forgepilot.common.redact import redact
from forgepilot.common.trace import current_request_id, current_trace_id

RESULT_ALLOWED = "allowed"
RESULT_DENIED = "denied"
RESULT_ERROR = "error"


@dataclass(frozen=True)
class AuditEntry:
    """一条审计记录。"""

    action: str
    resource_type: str
    resource_id: str | None = None
    principal_id: uuid.UUID | None = None
    result: str = RESULT_ALLOWED
    detail: dict[str, Any] = field(default_factory=dict)
    request_id: str | None = None
    trace_id: str | None = None

    def resolved(self) -> AuditEntry:
        """补上当前上下文里的 request_id / trace_id。"""
        return AuditEntry(
            action=self.action,
            resource_type=self.resource_type,
            resource_id=self.resource_id,
            principal_id=self.principal_id,
            result=self.result,
            detail=self.detail,
            request_id=self.request_id or current_request_id(),
            trace_id=self.trace_id or current_trace_id(),
        )


class AuditWriter:
    """审计记录写入器。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record(self, entry: AuditEntry) -> AuditLog:
        """写一条审计记录（不自行提交，由调用方决定事务边界）。"""
        resolved = entry.resolved()
        log = AuditLog(
            principal_id=resolved.principal_id,
            action=resolved.action,
            resource_type=resolved.resource_type,
            resource_id=resolved.resource_id,
            request_id=resolved.request_id,
            trace_id=resolved.trace_id,
            result=resolved.result,
            detail=redact(resolved.detail) if resolved.detail else None,
            created_at=datetime.now(UTC),
        )
        await self._session.execute(insert(AuditLog).values(**_to_values(log)))
        return log


def _to_values(log: AuditLog) -> dict[str, Any]:
    return {
        "principal_id": log.principal_id,
        "action": log.action,
        "resource_type": log.resource_type,
        "resource_id": log.resource_id,
        "request_id": log.request_id,
        "trace_id": log.trace_id,
        "result": log.result,
        "detail": log.detail,
        "created_at": log.created_at,
    }


async def audit_write(
    session: AsyncSession,
    *,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    principal_id: uuid.UUID | None = None,
    result: str = RESULT_ALLOWED,
    detail: dict[str, Any] | None = None,
) -> None:
    """便捷入口：记一条写操作审计。"""
    await AuditWriter(session).record(
        AuditEntry(
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            principal_id=principal_id,
            result=result,
            detail=detail or {},
        )
    )


async def audit_denied(
    session: AsyncSession,
    *,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    principal_id: uuid.UUID | None = None,
    reason: str = "",
) -> None:
    """记一条越权尝试（design §5.5：访问越权资源的尝试必记）。"""
    await AuditWriter(session).record(
        AuditEntry(
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            principal_id=principal_id,
            result=RESULT_DENIED,
            detail={"reason": reason},
        )
    )
