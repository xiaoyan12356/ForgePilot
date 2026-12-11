"""任务查询（design §3.3 查询接口）。

任务本身没有独立的权限模型 —— 能不能看一张单，取决于能不能看它**所属的工单**
（design §3.1.2 的 ``can_view``）。因此任务查询只负责取数，可见性由工单守卫
判定。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Task


@dataclass(frozen=True)
class TaskRecord:
    """一个任务的读出结构。"""

    id: uuid.UUID
    ticket_id: uuid.UUID
    round_no: int
    status: str
    env_type: str | None
    current_step: str | None
    created_at: datetime | None
    updated_at: datetime | None

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": str(self.id),
            "ticket_id": str(self.ticket_id),
            "round_no": self.round_no,
            "status": self.status,
        }
        for key, value in (
            ("env_type", self.env_type),
            ("current_step", self.current_step),
            ("created_at", self.created_at.isoformat() if self.created_at else None),
            ("updated_at", self.updated_at.isoformat() if self.updated_at else None),
        ):
            if value is not None:
                payload[key] = value
        return payload


async def get_task(session: AsyncSession, task_id: uuid.UUID) -> TaskRecord | None:
    """取一个任务。"""
    row = (
        await session.execute(
            select(
                Task.id,
                Task.ticket_id,
                Task.round_no,
                Task.status,
                Task.env_type,
                Task.current_step,
                Task.created_at,
                Task.updated_at,
            ).where(Task.id == task_id)
        )
    ).one_or_none()
    if row is None:
        return None
    return TaskRecord(
        id=row.id,
        ticket_id=row.ticket_id,
        round_no=row.round_no,
        status=row.status,
        env_type=row.env_type,
        current_step=row.current_step,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


async def get_task_ticket_id(session: AsyncSession, task_id: uuid.UUID) -> uuid.UUID | None:
    """取任务所属的工单 id —— 权限判定要用。"""
    row = (await session.execute(select(Task.ticket_id).where(Task.id == task_id))).one_or_none()
    return None if row is None else row[0]
