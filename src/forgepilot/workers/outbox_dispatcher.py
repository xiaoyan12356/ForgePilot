"""outbox 投递 worker（design §1.3.3 / ADR-005 / Task 11）。

四条硬约束：

1. **不丢事件**：抢占用 ``FOR UPDATE SKIP LOCKED``；投递、标记 ``published_at``
   与消费方的副作用在**同一个事务**里。进程在标记前被 kill，整笔回滚，
   事件仍是未投递状态，重启后重新投递。
2. **消费幂等**：去重表 ``processed_events`` 按 (消费者, event_id) 记账，
   同一事件重复投递只产生一次副作用（见 :mod:`forgepilot.common.event_bus`）。
3. **不静默丢弃**：消费失败计入 ``attempts``；达到重试上限时产生**告警**，
   事件仍留在 outbox 里（未标记 ``published_at``），可人工介入。
4. **只投递有人订阅的事件**：未被订阅的类型不抢占 —— 否则将来补上消费者时，
   事件已经被标记成「已投递」而永远收不到。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import OutboxEvent
from forgepilot.common.event_bus import DEFAULT_RETENTION_DAYS, Event, EventBus, Handler
from forgepilot.common.observability.logging import log_event
from forgepilot.common.observability.metrics import (
    observe_outbox_dispatch,
    observe_outbox_dispatch_latency,
)

logger = logging.getLogger(__name__)

#: 消费失败的重试上限（Task 11：连续失败 3 次进入重试上限并产生告警）
DEFAULT_MAX_ATTEMPTS = 3
#: 单批抢占的事件数
DEFAULT_BATCH_SIZE = 50
#: 轮询间隔（秒）—— 投递延迟 P95 < 10s 的主要来源是这个值
DEFAULT_POLL_INTERVAL = 1.0

#: 告警回调：(事件, 已尝试次数, 异常)
AlertCallback = Callable[[Event, int, BaseException], None]


@dataclass(frozen=True)
class Subscription:
    """一个消费者订阅。"""

    #: 消费者名 —— 去重键的一部分
    name: str
    #: 订阅的事件类型
    event_types: tuple[str, ...]
    #: 处理函数
    handler: Handler


@dataclass
class DispatchReport:
    """一轮投递的结果（投递过程中累加）。

    ``delivered`` 计的是**消费次数**而非事件数 —— 一个事件被两个消费者处理
    就是 2 次。
    """

    claimed: int = 0
    delivered: int = 0
    duplicates: int = 0
    failed: int = 0
    dead_lettered: int = 0
    purged: int = 0
    latencies: tuple[float, ...] = ()

    @property
    def ok(self) -> bool:
        return self.failed == 0


@dataclass
class _ClaimedEvent:
    """被抢占的一条事件。"""

    id: int
    created_at: datetime
    attempts: int
    event: Event


class OutboxDispatcher:
    """把 outbox 里的事件投递给消费者。"""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        subscriptions: Sequence[Subscription] = (),
        batch_size: int = DEFAULT_BATCH_SIZE,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        alert: AlertCallback | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._subscriptions = {sub.name: sub for sub in subscriptions}
        self._batch_size = batch_size
        self._max_attempts = max_attempts
        self._retention_days = retention_days
        self._alert = alert

    # -- 对外 ----------------------------------------------------------------
    async def dispatch_once(self, *, session: AsyncSession | None = None) -> DispatchReport:
        """跑一轮投递：抢占一批、逐条消费、标记已投递。

        传入 ``session`` 时**由调用方持有事务**（本方法不提交）—— 用于把
        「消费方写入 + 去重记录 + 标记已投递」放进同一个更大的事务。
        """
        if session is not None:
            return await self._dispatch(session)
        async with self._session_factory() as owned, owned.begin():
            return await self._dispatch(owned)

    async def _dispatch(self, session: AsyncSession) -> DispatchReport:
        report = DispatchReport()
        claimed = await self._claim(session)
        report.claimed = len(claimed)
        latencies: list[float] = []
        for item in claimed:
            delivered = await self._deliver(session, item, report)
            if delivered:
                latencies.append(self._latency(item))
        report.latencies = tuple(latencies)
        if report.delivered:
            # 去重记录只保留 7 天，清一次
            bus = EventBus(session, retention_days=self._retention_days)
            report.purged = await bus.purge_expired()
        return report

    async def run_forever(
        self,
        *,
        interval_seconds: float = DEFAULT_POLL_INTERVAL,
        stop_event: asyncio.Event | None = None,
        max_iterations: int | None = None,
    ) -> None:
        """常驻循环，直到 ``stop_event`` 被置位。"""
        iterations = 0
        while stop_event is None or not stop_event.is_set():
            report = await self.dispatch_once()
            if report.claimed or report.failed:
                log_event(
                    logger,
                    "outbox.dispatch_cycle",
                    level=logging.INFO,
                )
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                return
            if stop_event is not None:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
                except TimeoutError:
                    continue
            else:
                await asyncio.sleep(interval_seconds)

    # -- 内部 ----------------------------------------------------------------
    def _subscribed_types(self) -> tuple[str, ...]:
        types: set[str] = set()
        for subscription in self._subscriptions.values():
            types.update(subscription.event_types)
        return tuple(sorted(types))

    def _subscriptions_for(self, event_type: str) -> list[Subscription]:
        """订阅了该事件类型的全部消费者。"""
        return [
            subscription
            for subscription in self._subscriptions.values()
            if event_type in subscription.event_types
        ]

    async def _claim(self, session: AsyncSession) -> list[_ClaimedEvent]:
        """抢占一批未投递事件。

        ``FOR UPDATE SKIP LOCKED`` 让多个投递者各拿各的，互不阻塞。
        """
        types = self._subscribed_types()
        if not types:
            return []
        rows = (
            await session.execute(
                select(
                    OutboxEvent.id,
                    OutboxEvent.event_id,
                    OutboxEvent.type,
                    OutboxEvent.version,
                    OutboxEvent.created_at,
                    OutboxEvent.aggregate_type,
                    OutboxEvent.aggregate_id,
                    OutboxEvent.payload,
                    OutboxEvent.trace_id,
                    OutboxEvent.attempts,
                )
                .where(
                    OutboxEvent.published_at.is_(None),
                    OutboxEvent.attempts < self._max_attempts,
                    OutboxEvent.type.in_(types),
                )
                .order_by(OutboxEvent.created_at)
                .limit(self._batch_size)
                .with_for_update(skip_locked=True)
            )
        ).all()
        return [
            _ClaimedEvent(
                id=row.id,
                created_at=row.created_at,
                attempts=row.attempts,
                event=Event(
                    event_id=row.event_id,
                    type=row.type,
                    version=row.version,
                    occurred_at=row.created_at,
                    aggregate_type=row.aggregate_type,
                    aggregate_id=row.aggregate_id,
                    payload=row.payload or {},
                    trace_id=row.trace_id,
                ),
            )
            for row in rows
        ]

    async def _deliver(
        self, session: AsyncSession, item: _ClaimedEvent, report: DispatchReport
    ) -> bool:
        """把一条事件投给它订阅的**全部**消费者。返回是否全部成功。

        每个消费者一个独立保存点：某个消费者失败时只回滚它自己的写入与去重
        记录，其它消费者的成果原样保留 —— 下一轮重投时，已成功的消费者会被
        去重表认成「重复」而跳过，只有失败的那个会再跑一遍。

        只有**全部**消费者都成功，事件才标记为已投递。
        """
        subscriptions = self._subscriptions_for(item.event.type)
        if not subscriptions:
            return False

        failure: BaseException | None = None
        for subscription in subscriptions:
            ok, error = await self._consume(session, item, subscription, report)
            if not ok and failure is None:
                failure = error

        if failure is not None:
            await self._record_failure(session, item, failure, report)
            return False

        await self._mark_published(session, item)
        observe_outbox_dispatch_latency(item.event.type, self._latency(item))
        return True

    async def _consume(
        self,
        session: AsyncSession,
        item: _ClaimedEvent,
        subscription: Subscription,
        report: DispatchReport,
    ) -> tuple[bool, BaseException | None]:
        """交给一个消费者处理。返回 (是否成功, 失败原因)。"""
        bus = EventBus(session, retention_days=self._retention_days)
        savepoint = await session.begin_nested()
        try:
            result = await bus.dispatch(subscription.name, item.event, subscription.handler)
            await savepoint.commit()
        except Exception as exc:
            await savepoint.rollback()
            return False, exc

        if result.duplicate:
            report.duplicates += 1
        else:
            report.delivered += 1
            observe_outbox_dispatch(item.event.type, "delivered")
        return True, None

    async def _mark_published(self, session: AsyncSession, item: _ClaimedEvent) -> None:
        # 分区表的 UPDATE 必须带上分区键，否则无法定位行
        await session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id == item.id, OutboxEvent.created_at == item.created_at)
            .values(published_at=datetime.now(UTC))
        )

    async def _record_failure(
        self,
        session: AsyncSession,
        item: _ClaimedEvent,
        exc: BaseException,
        report: DispatchReport,
    ) -> None:
        attempts = item.attempts + 1
        await session.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id == item.id, OutboxEvent.created_at == item.created_at)
            .values(attempts=attempts)
        )
        report.failed += 1
        observe_outbox_dispatch(item.event.type, "failed")

        # 日志行的字段是固定的（design §7.1），事件号这类定位信息走告警回调
        if attempts >= self._max_attempts:
            report.dead_lettered += 1
            observe_outbox_dispatch(item.event.type, "dead_lettered")
            log_event(
                logger,
                "outbox.delivery_exhausted",
                level=logging.ERROR,
                error_code="OUTBOX_DELIVERY_EXHAUSTED",
                ticket_no=item.event.aggregate_id,
            )
            if self._alert is not None:
                self._alert(item.event, attempts, exc)
        else:
            log_event(
                logger,
                "outbox.delivery_failed",
                level=logging.WARNING,
                error_code="OUTBOX_DELIVERY_FAILED",
                ticket_no=item.event.aggregate_id,
            )

    @staticmethod
    def _latency(item: _ClaimedEvent) -> float:
        """事件从写入到投递完成的延迟（秒）。"""
        return max(0.0, (datetime.now(UTC) - item.created_at).total_seconds())


def build_dispatcher(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    subscriptions: Sequence[Subscription] = (),
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> OutboxDispatcher:
    """装配一个投递器（生产与测试共用同一套装配逻辑）。"""
    return OutboxDispatcher(
        session_factory,
        subscriptions=subscriptions,
        max_attempts=max_attempts,
    )


__all__ = [
    "AlertCallback",
    "DispatchReport",
    "OutboxDispatcher",
    "Subscription",
    "build_dispatcher",
]
