"""事件总线：消费端幂等去重（design §1.3.3 / Task 11）。

两条语义：

1. **去重键是 (消费者, event_id)** —— 同一个事件可以被多个消费者各处理一次，
   但同一个消费者对同一个事件只产生一次副作用。
2. **去重记录与副作用同事务** —— 去重记录的插入与消费方的写入在同一个事务里。
   消费方抛错 → 整笔回滚（含去重记录）→ 事件可以重投；
   消费方成功 → 去重记录与副作用一起提交。

第 2 条是关键：若去重记录先于副作用单独提交，进程在两者之间挂掉时，
事件重投会被去重表挡下，副作用**永远不会发生** —— 事件就这么丢了。
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import ProcessedEvent

#: 去重记录保留天数（Task 11 验收标准：去重记录保留 7 天）
DEFAULT_RETENTION_DAYS = 7

#: 消费端处理函数：拿到事件与当前会话
Handler = Callable[["Event", AsyncSession], Awaitable[None]]


@dataclass(frozen=True)
class Event:
    """从 outbox 取出的一条事件（design §3.4.1 的事件信封）。"""

    event_id: uuid.UUID
    type: str
    version: int
    occurred_at: datetime
    aggregate_type: str
    aggregate_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    trace_id: str | None = None


@dataclass(frozen=True)
class DispatchResult:
    """一次消费的结果。"""

    consumer: str
    event_id: uuid.UUID
    handled: bool
    duplicate: bool


class EventBus:
    """带去重的事件分发器。

    分发器与消费方**共用同一个会话**，因此消费方的写入与去重记录天然同事务。
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
    ) -> None:
        self._session = session
        self._retention_days = retention_days

    async def dispatch(self, consumer: str, event: Event, handler: Handler) -> DispatchResult:
        """把事件交给消费者处理。

        已经处理过的事件直接跳过（不重复产生副作用）。
        """
        if not await self._claim(consumer, event):
            return DispatchResult(
                consumer=consumer, event_id=event.event_id, handled=False, duplicate=True
            )
        await handler(event, self._session)
        return DispatchResult(
            consumer=consumer, event_id=event.event_id, handled=True, duplicate=False
        )

    async def purge_expired(self, *, now: datetime | None = None) -> int:
        """清理超过保留期的去重记录，返回删除行数。

        保留期内的记录**不动** —— 去重窗口没过，同一事件仍会被认成重复。
        """
        cutoff = (now or datetime.now(UTC)) - timedelta(days=self._retention_days)
        result = cast(
            "CursorResult[Any]",
            await self._session.execute(
                delete(ProcessedEvent).where(ProcessedEvent.processed_at < cutoff)
            ),
        )
        return result.rowcount or 0

    async def _claim(self, consumer: str, event: Event) -> bool:
        """登记去重记录；返回 False 表示这个事件此前已处理过。"""
        result = cast(
            "CursorResult[Any]",
            await self._session.execute(
                pg_insert(ProcessedEvent)
                .values(
                    consumer=consumer,
                    event_id=event.event_id,
                    processed_at=datetime.now(UTC),
                )
                .on_conflict_do_nothing(index_elements=["consumer", "event_id"])
            ),
        )
        return (result.rowcount or 0) > 0
