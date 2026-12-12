"""经验条目的入库、采纳与检索（design §4.2.10 experience_entries，X10）。

**只入库 + 人工采纳，不自动生效**（X10）：新条目一律 ``pending_adopt``，
只有 ``POST /agent/experience/{id}/adopt`` 之后才变成 ``adopted``。
不采纳的条目**永远不会被注入**。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import ExperienceEntry
from forgepilot.domain.experience.extractor import CandidateExperience

#: 经验条目的状态
STATE_PENDING_ADOPT = "pending_adopt"
STATE_ADOPTED = "adopted"
STATE_REJECTED = "rejected"


@dataclass(frozen=True)
class ExperienceRef:
    """一条经验条目。"""

    id: uuid.UUID
    scope: str
    pattern: str
    state: str
    source_ticket_id: uuid.UUID | None = None
    source_round: int | None = None
    adopted_by: uuid.UUID | None = None
    adopted_at: datetime | None = None
    injected_count: int = 0

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "scope": self.scope,
            "pattern": self.pattern,
            "state": self.state,
            "source_ticket_id": str(self.source_ticket_id) if self.source_ticket_id else None,
            "source_round": self.source_round,
            "adopted_by": str(self.adopted_by) if self.adopted_by else None,
            "adopted_at": self.adopted_at.isoformat() if self.adopted_at else None,
            "injected_count": self.injected_count,
        }


class ExperienceStore:
    """经验条目的落库与检索。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def save(
        self,
        candidates: list[CandidateExperience],
        *,
        source_ticket_id: uuid.UUID | None = None,
        source_round: int | None = None,
    ) -> list[ExperienceRef]:
        """候选经验入库 —— 状态一律 ``pending_adopt``。"""
        saved: list[ExperienceRef] = []
        for candidate in candidates:
            entry = ExperienceEntry(
                id=uuid.uuid4(),
                scope=candidate.scope,
                pattern=candidate.pattern,
                source_ticket_id=source_ticket_id,
                source_round=source_round,
                state=STATE_PENDING_ADOPT,
                adopted_by=None,
                adopted_at=None,
                injected_count=0,
            )
            self._session.add(entry)
            saved.append(_to_ref(entry))
        await self._session.flush()
        return saved

    async def adopt(self, *, entry_id: uuid.UUID, principal_id: uuid.UUID) -> ExperienceRef | None:
        """人工采纳。只有这一步之后条目才会被检索注入。"""
        adopted_at = datetime.now(UTC)
        await self._session.execute(
            update(ExperienceEntry)
            .where(ExperienceEntry.id == entry_id)
            .values(state=STATE_ADOPTED, adopted_by=principal_id, adopted_at=adopted_at)
        )
        return await self.get(entry_id)

    async def reject(self, *, entry_id: uuid.UUID) -> ExperienceRef | None:
        """人工否决 —— 否决的条目永不注入。"""
        await self._session.execute(
            update(ExperienceEntry)
            .where(ExperienceEntry.id == entry_id)
            .values(state=STATE_REJECTED)
        )
        return await self.get(entry_id)

    async def bump_injected(self, entry_id: uuid.UUID) -> None:
        """记一次注入。"""
        await self._session.execute(
            update(ExperienceEntry)
            .where(ExperienceEntry.id == entry_id)
            .values(injected_count=ExperienceEntry.injected_count + 1)
        )

    async def get(self, entry_id: uuid.UUID) -> ExperienceRef | None:
        row = (
            await self._session.execute(
                select(ExperienceEntry).where(ExperienceEntry.id == entry_id)
            )
        ).scalar_one_or_none()
        return None if row is None else _to_ref(row)

    async def search(
        self,
        *,
        keyword: str | None = None,
        scope: str | None = None,
        state: str | None = None,
    ) -> list[ExperienceRef]:
        """按关键词 / 范围 / 状态检索。"""
        stmt = select(ExperienceEntry)
        if keyword:
            stmt = stmt.where(ExperienceEntry.pattern.ilike(f"%{keyword}%"))
        if scope:
            stmt = stmt.where(ExperienceEntry.scope == scope)
        if state:
            stmt = stmt.where(ExperienceEntry.state == state)
        rows = (await self._session.execute(stmt.order_by(ExperienceEntry.created_at))).scalars()
        return [_to_ref(row) for row in rows.all()]


def _to_ref(row: ExperienceEntry) -> ExperienceRef:
    return ExperienceRef(
        id=row.id,
        scope=row.scope,
        pattern=row.pattern,
        state=row.state,
        source_ticket_id=row.source_ticket_id,
        source_round=row.source_round,
        adopted_by=row.adopted_by,
        adopted_at=row.adopted_at,
        injected_count=row.injected_count,
    )


__all__ = [
    "STATE_ADOPTED",
    "STATE_PENDING_ADOPT",
    "STATE_REJECTED",
    "ExperienceRef",
    "ExperienceStore",
]
