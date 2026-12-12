"""站内消息查询（design §3.3 的 ``GET /notifications``）。

读模型只返回**当前主体自己的**消息 —— 收件人条件写在 SQL 里，
不在应用层后置过滤（与 :mod:`forgepilot.domain.tickets.queries` 同理）。

**未读数单独查**：未读数要覆盖全部未读消息，不能受分页限制影响 ——
若用当前页的 ``len(items)`` 推算，翻到第二页时未读数会突然变小，
用户会以为自己读完了。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Notification

#: 列表项的列投影。
#:
#: 显式列出列而不是 ``select(Notification)`` —— 会话绑定在连接上时，
#: 实体查询返回的行按属性名取列会抛 ``AttributeError``（见 tickets/queries.py）。
SUMMARY_COLUMNS = (
    Notification.id,
    Notification.event_id,
    Notification.event_type,
    Notification.principal_id,
    Notification.ticket_id,
    Notification.ticket_no,
    Notification.title,
    Notification.body,
    Notification.level,
    Notification.error_code,
    Notification.trace_id,
    Notification.action_url,
    Notification.read_at,
    Notification.meta,
    Notification.created_at,
)


@dataclass(frozen=True)
class NotificationRecord:
    """一条站内消息。"""

    id: uuid.UUID
    event_id: uuid.UUID
    event_type: str
    principal_id: uuid.UUID
    ticket_id: uuid.UUID | None
    ticket_no: str | None
    title: str
    body: str
    level: str
    error_code: str | None
    trace_id: str | None
    action_url: str | None
    read_at: datetime | None
    meta: dict[str, Any]
    created_at: datetime

    @property
    def read(self) -> bool:
        return self.read_at is not None

    def to_payload(self) -> dict[str, Any]:
        """接口载荷。

        **缺省字段一律省略**（design §3.1.1）：``read_at`` 为空时用
        ``read: false`` 表达，不返回 ``"read_at": null``。
        """
        payload: dict[str, Any] = {
            "id": str(self.id),
            "event_id": str(self.event_id),
            "event_type": self.event_type,
            "title": self.title,
            "body": self.body,
            "level": self.level,
            "read": self.read,
            "created_at": self.created_at.isoformat(),
        }
        optional = {
            "ticket_id": str(self.ticket_id) if self.ticket_id else None,
            "ticket_no": self.ticket_no,
            "error_code": self.error_code,
            "trace_id": self.trace_id,
            "action_url": self.action_url,
            "read_at": self.read_at.isoformat() if self.read_at else None,
        }
        for key, value in optional.items():
            if value is not None:
                payload[key] = value
        return payload


@dataclass(frozen=True)
class NotificationPage:
    """一页站内消息 + 未读数。

    未读数是**全量**的（不受分页影响），因此单独放在结果里而不是让调用方
    从 ``items`` 里数。
    """

    items: list[NotificationRecord] = field(default_factory=list)
    unread: int = 0

    def to_payload(self) -> dict[str, Any]:
        return {
            "items": [item.to_payload() for item in self.items],
            "unread": self.unread,
        }


async def list_notifications(
    session: AsyncSession,
    principal_id: uuid.UUID,
    *,
    limit: int = 20,
    unread_only: bool = False,
) -> NotificationPage:
    """列出当前主体的站内消息（新→旧）并给出未读数。

    ``unread_only`` 只影响**列表**，未读数始终是全量未读数。
    """
    stmt = select(*SUMMARY_COLUMNS).where(Notification.principal_id == principal_id)
    if unread_only:
        stmt = stmt.where(Notification.read_at.is_(None))
    stmt = stmt.order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit)

    rows = (await session.execute(stmt)).all()
    items = [_to_record(row) for row in rows]
    return NotificationPage(items=items, unread=await unread_count(session, principal_id))


async def unread_count(session: AsyncSession, principal_id: uuid.UUID) -> int:
    """当前主体的未读消息数。"""
    count = (
        await session.execute(
            select(func.count())
            .select_from(Notification)
            .where(Notification.principal_id == principal_id, Notification.read_at.is_(None))
        )
    ).scalar_one()
    return int(count)


def _to_record(row: Any) -> NotificationRecord:
    return NotificationRecord(
        id=row.id,
        event_id=row.event_id,
        event_type=row.event_type,
        principal_id=row.principal_id,
        ticket_id=row.ticket_id,
        ticket_no=row.ticket_no,
        title=row.title,
        body=row.body,
        level=row.level,
        error_code=row.error_code,
        trace_id=row.trace_id,
        action_url=row.action_url,
        read_at=row.read_at,
        meta=dict(row.meta or {}),
        created_at=row.created_at,
    )
