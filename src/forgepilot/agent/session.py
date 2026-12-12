"""M9 的会话管理（design §3.3 对话接口 / §1.4.5 对话链路）。

会话是「一轮对话」：建会话 → 发消息 → 看详情。**跨会话定位**要读历史会话，
所以会话必须落库（表见 :mod:`forgepilot.adapters.db.models`，偏差 D-28）。

会话本身**不承载业务状态** —— 修复进度记在工单上（design §1.4.2），
所以中途切会话不会中断修复。
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import AgentSession

#: 消息角色
ROLE_USER = "user"
ROLE_AGENT = "agent"


@dataclass(frozen=True)
class AgentMessage:
    """一条消息。"""

    id: uuid.UUID
    role: str
    body: str
    created_at: datetime

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "role": self.role,
            "body": self.body,
            "created_at": self.created_at.isoformat(),
        }


@dataclass(frozen=True)
class AgentSessionRecord:
    """一个会话。"""

    id: uuid.UUID
    principal_id: uuid.UUID
    context_ticket_ids: tuple[uuid.UUID, ...] = ()
    messages: tuple[AgentMessage, ...] = ()
    created_at: datetime | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "session_id": str(self.id),
            "principal_id": str(self.principal_id),
            "context_ticket_ids": [str(item) for item in self.context_ticket_ids],
            "messages": [message.to_payload() for message in self.messages],
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class SessionService:
    """会话的落库与读取。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        principal_id: uuid.UUID,
        context_ticket_ids: Sequence[uuid.UUID] = (),
    ) -> AgentSessionRecord:
        """新建会话（可携带上下文工单 id）。"""
        record = AgentSession(
            id=uuid.uuid4(),
            principal_id=principal_id,
            context_ticket_ids=[str(item) for item in context_ticket_ids],
            messages=[],
        )
        self._session.add(record)
        await self._session.flush()
        return _to_record(record)

    async def list(self, *, principal_id: uuid.UUID) -> list[AgentSessionRecord]:
        """当前用户的会话列表 —— 跨会话定位的来源（design §3.3）。"""
        rows = (
            await self._session.execute(
                select(AgentSession)
                .where(AgentSession.principal_id == principal_id)
                .order_by(AgentSession.created_at.desc())
            )
        ).scalars()
        return [_to_record(row) for row in rows.all()]

    async def get(
        self, *, principal_id: uuid.UUID, session_id: uuid.UUID
    ) -> AgentSessionRecord | None:
        """取一个会话（不是本人的就当不存在 —— 会话也是私有资源）。"""
        row = (
            await self._session.execute(
                select(AgentSession).where(
                    AgentSession.id == session_id,
                    AgentSession.principal_id == principal_id,
                )
            )
        ).scalar_one_or_none()
        return None if row is None else _to_record(row)

    async def append_message(
        self,
        *,
        principal_id: uuid.UUID,
        session_id: uuid.UUID,
        role: str,
        body: str,
    ) -> AgentSessionRecord | None:
        """往会话里追加一条消息。"""
        record = await self.get(principal_id=principal_id, session_id=session_id)
        if record is None:
            return None
        messages = [message.to_payload() for message in record.messages] + [
            {
                "id": str(uuid.uuid4()),
                "role": role,
                "body": body,
                "created_at": datetime.now(UTC).isoformat(),
            }
        ]
        await self._session.execute(
            update(AgentSession).where(AgentSession.id == session_id).values(messages=messages)
        )
        return await self.get(principal_id=principal_id, session_id=session_id)


def _to_record(row: AgentSession) -> AgentSessionRecord:
    messages = tuple(
        AgentMessage(
            id=uuid.UUID(str(item["id"])),
            role=str(item.get("role", ROLE_USER)),
            body=str(item.get("body", "")),
            created_at=datetime.fromisoformat(str(item["created_at"])),
        )
        for item in (row.messages or [])
        if isinstance(item, dict) and "id" in item
    )
    context_ids = tuple(uuid.UUID(str(item)) for item in (row.context_ticket_ids or []) if item)
    return AgentSessionRecord(
        id=row.id,
        principal_id=row.principal_id,
        context_ticket_ids=context_ids,
        messages=messages,
        created_at=row.created_at,
    )


__all__ = [
    "ROLE_AGENT",
    "ROLE_USER",
    "AgentMessage",
    "AgentSessionRecord",
    "SessionService",
]
