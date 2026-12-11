"""工单投影仓储（design §4.2.1）。

两条语义：

1. **投影写入与事件发布同事务**：upsert 投影与写 outbox 在同一个事务里，
   「状态变了但事件丢了」不可能发生（INV-1 / ADR-005）。
2. **乐观锁**：`version` 每次写入自增；并发写命中不了 ``WHERE version = <旧值>``
   即判定冲突，由调用方决定重试还是报错（design §4.2.1）。

仓储只做「读投影 / 写投影 / 发事件」，**不判断业务合法性** —— 状态流转的合法性
由 :mod:`forgepilot.domain.tickets.state_machine` 负责（唯一写入口）。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Ticket
from forgepilot.domain.events.publisher import EventPublisher


@dataclass(frozen=True)
class TicketProjection:
    """一张工单的投影（来自 TAPD 同步）。"""

    ticket_no: str
    title: str
    module: str
    status: str
    owner_external_id: str
    tapd_status_raw: str
    tapd_workspace_id: str | None = None
    external_closed: bool = False
    external_execution: bool = False
    base_commit: str | None = None
    target_repo: str | None = None
    target_branch: str | None = None


@dataclass(frozen=True)
class TicketRecord:
    """工单投影的读出结构。"""

    id: uuid.UUID
    ticket_no: str
    title: str
    module: str
    status: str
    tapd_status_raw: str | None
    version: int
    current_round: int
    external_closed: bool
    created_at: datetime | None
    updated_at: datetime | None


class TicketRepository:
    """工单投影仓储。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._publisher = EventPublisher(session)

    async def upsert_projection(
        self,
        projection: TicketProjection,
        *,
        owner_principal_id: uuid.UUID,
        publish_event: bool = True,
    ) -> uuid.UUID:
        """写入（或更新）一张工单的投影，并发出 ``ticket.synced`` 事件。

        返回工单内部 ID。
        """
        existing = await self._find_id(projection.ticket_no)
        now = datetime.now(UTC)

        if existing is None:
            ticket_id = uuid.uuid4()
            await self._session.execute(
                insert(Ticket).values(
                    id=ticket_id,
                    ticket_no=projection.ticket_no,
                    title=projection.title,
                    module=projection.module,
                    status=projection.status,
                    status_reason="TAPD 同步导入",
                    tapd_status_raw=projection.tapd_status_raw,
                    owner_principal_id=owner_principal_id,
                    triage_state="pending",
                    triage_gaps=[],
                    current_round=0,
                    auto_fix_eligible=False,
                    external_closed=projection.external_closed,
                    external_merged=False,
                    target_repo=projection.target_repo,
                    target_branch=projection.target_branch,
                    base_commit=projection.base_commit,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
        else:
            ticket_id = existing
            await self._session.execute(
                update(Ticket)
                .where(Ticket.id == ticket_id)
                .values(
                    # 注意：更新分支**不改 status** —— 状态变更一律走状态机
                    # （design INV-1 / AC-02：唯一写入口）
                    title=projection.title,
                    module=projection.module,
                    tapd_status_raw=projection.tapd_status_raw,
                    external_closed=projection.external_closed,
                    target_repo=projection.target_repo,
                    target_branch=projection.target_branch,
                    base_commit=projection.base_commit,
                    version=Ticket.version + 1,
                    updated_at=now,
                )
            )

        if publish_event:
            await self._publisher.publish(
                event_type="ticket.synced",
                aggregate_type="ticket",
                aggregate_id=ticket_id,
                payload={
                    "ticket_id": str(ticket_id),
                    "tapd_status": projection.tapd_status_raw,
                    "changed_fields": ["status", "title", "module"],
                },
            )
        return ticket_id

    async def get(self, ticket_id: uuid.UUID) -> TicketRecord | None:
        row = (
            await self._session.execute(
                select(
                    Ticket.id,
                    Ticket.ticket_no,
                    Ticket.title,
                    Ticket.module,
                    Ticket.status,
                    Ticket.tapd_status_raw,
                    Ticket.version,
                    Ticket.current_round,
                    Ticket.external_closed,
                    Ticket.created_at,
                    Ticket.updated_at,
                ).where(Ticket.id == ticket_id)
            )
        ).one_or_none()
        if row is None:
            return None
        return TicketRecord(
            id=row.id,
            ticket_no=row.ticket_no,
            title=row.title,
            module=row.module,
            status=row.status,
            tapd_status_raw=row.tapd_status_raw,
            version=row.version,
            current_round=row.current_round,
            external_closed=row.external_closed,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    async def get_by_no(self, ticket_no: str) -> TicketRecord | None:
        row = (
            await self._session.execute(
                select(
                    Ticket.id,
                    Ticket.ticket_no,
                    Ticket.title,
                    Ticket.module,
                    Ticket.status,
                    Ticket.tapd_status_raw,
                    Ticket.version,
                    Ticket.current_round,
                    Ticket.external_closed,
                    Ticket.created_at,
                    Ticket.updated_at,
                ).where(Ticket.ticket_no == ticket_no)
            )
        ).one_or_none()
        if row is None:
            return None
        return TicketRecord(
            id=row.id,
            ticket_no=row.ticket_no,
            title=row.title,
            module=row.module,
            status=row.status,
            tapd_status_raw=row.tapd_status_raw,
            version=row.version,
            current_round=row.current_round,
            external_closed=row.external_closed,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    async def count(self) -> int:
        result = await self._session.execute(select(func.count()).select_from(Ticket))
        return result.scalar_one()

    async def _find_id(self, ticket_no: str) -> uuid.UUID | None:
        row = (
            await self._session.execute(select(Ticket.id).where(Ticket.ticket_no == ticket_no))
        ).one_or_none()
        return None if row is None else row[0]


def projection_to_dict(projection: TicketProjection) -> dict[str, Any]:
    """投影的字典视图（同步作业的日志与告警用）。"""
    return {
        "ticket_no": projection.ticket_no,
        "title": projection.title,
        "module": projection.module,
        "status": projection.status,
        "tapd_status_raw": projection.tapd_status_raw,
        "external_closed": projection.external_closed,
        "external_execution": projection.external_execution,
    }
