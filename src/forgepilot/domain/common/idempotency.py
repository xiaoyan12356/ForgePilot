"""幂等键登记与首次结果回放（design ADR-012 / §3.1.4）。

三条语义：

1. **同 key 同请求体** → 返回首次的结果快照，不重复执行副作用。
2. **同 key 不同请求体** → ``409 IDEMPOTENCY_KEY_CONFLICT``（客户端 bug，不能返回
   错的结果让人以为生效了）。
3. **并发同 key** → PostgreSQL 唯一索引上只有一个能插入成功，其余读到快照返回
   （ADR-012 的原话：「在 PG 唯一索引上只有一个能插入成功，另一个读到快照返回」）。

登记与快照更新分两步：先插入一条 ``response_snapshot IS NULL`` 的「占用中」记录，
执行完副作用再把快照写回。这样并发方能看到「有人在处理」而不是误判成「已完成」。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, cast

from sqlalchemy import CursorResult, delete, func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import IdempotencyKey

#: 幂等键保留天数（design §3.1.4 未规定，取与审计日志同量级的一周）
RETENTION_DAYS = 7


class IdempotencyOutcome(StrEnum):
    """一次 acquire 的结果。"""

    #: 抢到了，需要执行副作用
    ACQUIRED = "acquired"
    #: 已有完成记录，直接回放快照
    REPLAYED = "replayed"
    #: 同 key 不同请求体
    CONFLICT = "conflict"
    #: 同 key 正在处理中，且等待超时
    IN_PROGRESS = "in_progress"


@dataclass(frozen=True)
class Reservation:
    """一次 acquire 的结果。"""

    outcome: IdempotencyOutcome
    key: str
    endpoint: str
    resource_id: uuid.UUID | None = None
    response_snapshot: dict[str, Any] | None = None
    request_hash: str = ""


def compute_request_hash(payload: Any) -> str:
    """请求体指纹。

    统一走「规范化 JSON → sha256」，保证同一语义请求（键序不同）得到同一指纹。
    """
    if isinstance(payload, (bytes, bytearray)):
        raw = bytes(payload)
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    return hashlib.sha256(raw).hexdigest()


class IdempotencyStore:
    """幂等键登记与回放。"""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def acquire(
        self,
        *,
        key: str,
        endpoint: str,
        request_hash: str,
        wait_seconds: float = 5.0,
        poll_interval: float = 0.05,
    ) -> Reservation:
        """登记一次请求。

        抢到 → ``ACQUIRED``；已有完成记录 → ``REPLAYED``；请求体不一致 → ``CONFLICT``；
        别人正在处理且等不到 → ``IN_PROGRESS``。
        """
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                # 用 savepoint，避免插入失败把外层事务置为 aborted
                async with self._session.begin_nested():
                    await self._session.execute(text("SET LOCAL lock_timeout = '500ms'"))
                    self._session.add(
                        IdempotencyKey(
                            key=key,
                            endpoint=endpoint,
                            request_hash=request_hash,
                            created_at=datetime.now().astimezone(),
                        )
                    )
                    await self._session.flush()
                return Reservation(
                    outcome=IdempotencyOutcome.ACQUIRED,
                    key=key,
                    endpoint=endpoint,
                    request_hash=request_hash,
                )
            except IntegrityError:
                # 唯一键冲突 → 已存在记录
                pass
            except DBAPIError:
                # 可能是 lock_timeout：并发方正持有该行的事务
                if time.monotonic() >= deadline:
                    return Reservation(
                        outcome=IdempotencyOutcome.IN_PROGRESS,
                        key=key,
                        endpoint=endpoint,
                        request_hash=request_hash,
                    )
                await asyncio.sleep(poll_interval)
                continue

            record = await self._fetch(key, endpoint)
            if record is None:
                # 对方回滚了登记，重新抢
                continue
            if record[1] != request_hash:
                return Reservation(
                    outcome=IdempotencyOutcome.CONFLICT,
                    key=key,
                    endpoint=endpoint,
                    request_hash=request_hash,
                )
            if record[2] is not None:
                return Reservation(
                    outcome=IdempotencyOutcome.REPLAYED,
                    key=key,
                    endpoint=endpoint,
                    resource_id=record[0],
                    response_snapshot=record[2],
                    request_hash=request_hash,
                )
            if time.monotonic() >= deadline:
                return Reservation(
                    outcome=IdempotencyOutcome.IN_PROGRESS,
                    key=key,
                    endpoint=endpoint,
                    request_hash=request_hash,
                )
            await asyncio.sleep(poll_interval)

    async def complete(
        self,
        reservation: Reservation,
        *,
        resource_id: uuid.UUID | None,
        response_snapshot: dict[str, Any] | None,
    ) -> None:
        """副作用执行完毕，写回首次结果快照。"""
        await self._session.execute(
            select(IdempotencyKey).where(
                IdempotencyKey.key == reservation.key,
                IdempotencyKey.endpoint == reservation.endpoint,
            )
        )
        await self._session.execute(
            update(IdempotencyKey)
            .where(
                IdempotencyKey.key == reservation.key,
                IdempotencyKey.endpoint == reservation.endpoint,
            )
            .values(resource_id=resource_id, response_snapshot=response_snapshot)
        )

    async def release(self, reservation: Reservation) -> None:
        """副作用失败：撤销登记，让下一次重试能重新执行。

        不撤销的后果是：这个键会被永远标记成「处理中」，重试全部拿不到结果。
        """
        await self._session.execute(
            delete(IdempotencyKey).where(
                IdempotencyKey.key == reservation.key,
                IdempotencyKey.endpoint == reservation.endpoint,
            )
        )

    async def purge_expired(self, *, now: datetime | None = None) -> int:
        """清理超过保留期的幂等记录。"""
        result = cast(
            "CursorResult[Any]",
            await self._session.execute(
                delete(IdempotencyKey).where(
                    IdempotencyKey.created_at
                    < func.now() - text(f"INTERVAL '{RETENTION_DAYS} days'")
                )
            ),
        )
        return result.rowcount or 0

    async def _fetch(
        self, key: str, endpoint: str
    ) -> tuple[uuid.UUID | None, str, dict[str, Any] | None] | None:
        row = (
            await self._session.execute(
                select(
                    IdempotencyKey.resource_id,
                    IdempotencyKey.request_hash,
                    IdempotencyKey.response_snapshot,
                ).where(
                    IdempotencyKey.key == key,
                    IdempotencyKey.endpoint == endpoint,
                )
            )
        ).one_or_none()
        if row is None:
            return None
        return row[0], row[1], row[2]
