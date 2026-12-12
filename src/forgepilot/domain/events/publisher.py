"""领域事件发布（design §3.4 / ADR-005）。

事件信封七字段（design §3.4.1）：

.. code-block:: json

    {
      "event_id": "01J8X...", "type": "ticket.status_changed", "version": 1,
      "occurred_at": "2026-12-09T10:00:00+08:00",
      "aggregate": {"type": "ticket", "id": "01J8X..."},
      "payload": {...}, "trace_id": "..."
    }

**发布与业务写入同事务**（INV-1）：调用方把自己的写入与 ``publish`` 放在同一个
事务里，事件要么和状态一起提交，要么一起回滚 —— 不存在「状态变了但事件丢了」。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import OutboxEvent
from forgepilot.common.trace import current_trace_id

#: 事件类型
TICKET_SYNCED = "ticket.synced"
TICKET_TRIAGED = "ticket.triaged"
TICKET_STATUS_CHANGED = "ticket.status_changed"
TICKET_READY = "ticket.ready"
TASK_CREATED = "task.created"
TASK_PROGRESS = "task.progress"
TASK_ARTIFACT_READY = "task.artifact_ready"
#: 任务没能跑完（超时熔断 / 步数上限 / 失败）——
#: 载荷里带 ``error_code``，告警级别由它决定（design §7.3）
TASK_FAILED = "task.failed"
VERIFICATION_COMPLETED = "verification.completed"
EVIDENCE_MATERIALIZED = "evidence.materialized"
TICKET_READY_FOR_REVIEW = "ticket.ready_for_review"
PR_MERGED = "pr.merged"
PR_MERGE_FAILED = "pr.merge_failed"
#: 合入**受理**事件（人点了「同意合入」，异步受理语义，design §1.4.3）
PR_MERGE_REQUESTED = "pr.merge_requested"
OPINION_CREATED = "opinion.created"
OPINION_CONSUMED = "opinion.consumed"
ENVIRONMENT_UNAVAILABLE = "environment.unavailable"
DEPENDENCY_DEGRADED = "dependency.degraded"


@dataclass(frozen=True)
class EventEnvelope:
    """事件信封。"""

    event_id: uuid.UUID
    type: str
    version: int
    occurred_at: datetime
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    trace_id: str | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "event_id": str(self.event_id),
            "type": self.type,
            "version": self.version,
            "occurred_at": self.occurred_at.isoformat(),
            "aggregate": {"type": self.aggregate_type, "id": self.aggregate_id},
            "payload": self.payload,
            "trace_id": self.trace_id,
        }


class EventPublisher:
    """把领域事件写进 outbox。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def publish(
        self,
        *,
        event_type: str,
        aggregate_type: str,
        aggregate_id: str | uuid.UUID,
        payload: dict[str, Any] | None = None,
        version: int = 1,
    ) -> EventEnvelope:
        """写一条事件（**不自行提交**，由调用方决定事务边界）。"""
        envelope = EventEnvelope(
            event_id=uuid.uuid4(),
            type=event_type,
            version=version,
            occurred_at=datetime.now(UTC),
            aggregate_type=aggregate_type,
            aggregate_id=str(aggregate_id),
            payload=payload or {},
            trace_id=current_trace_id(),
        )
        await self._session.execute(
            insert(OutboxEvent).values(
                event_id=envelope.event_id,
                type=envelope.type,
                version=envelope.version,
                aggregate_type=envelope.aggregate_type,
                aggregate_id=envelope.aggregate_id,
                payload=envelope.payload,
                trace_id=envelope.trace_id,
                created_at=envelope.occurred_at,
                attempts=0,
            )
        )
        return envelope
