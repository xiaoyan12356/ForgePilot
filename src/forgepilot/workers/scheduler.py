"""调度 worker（design ADR-006 / §6.3，Task 18）。

常驻进程：每一轮做四件事 ——

1. **回收租约**：把租约到期的任务放回「排队中」（宿主被 ``kill -9`` 后的兜底）。
2. **抢占**：用 ``FOR UPDATE SKIP LOCKED`` 抢一批「排队中」的任务。
3. **判定是否派发**：并发上限、时间窗、队列深度三条背压规则 ——
   任一不满足，任务**保持「排队中」**，不报错、不丢弃（design §6.3、EDGE-20）。
4. **分配执行环境**：分到环境的任务推进到「执行中」并写入墙钟超时。

「自动修复只在 09:00–20:00（Asia/Shanghai）触发」这条规则**只挡派发**，
不挡入队 —— 窗口外已就绪的单**排队等待**而不是被丢弃。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from forgepilot.common.observability.logging import log_event
from forgepilot.orchestration.env.allocator import EnvAllocator
from forgepilot.orchestration.env.registry import EnvRegistry
from forgepilot.orchestration.scheduler.config import SchedulerConfig
from forgepilot.orchestration.scheduler.queue import DispatchReport, TaskQueue

logger = logging.getLogger(__name__)

#: 调度器实例标识 —— 写进 ``tasks.locked_by``，用于「谁抢到了这一条」的排查
DEFAULT_WORKER_ID = "scheduler-1"

#: 告警回调：(事件名, 错误码, 说明)
AlertCallback = Callable[[str, str, str], None]


class SchedulerWorker:
    """抢占式调度 worker。"""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        *,
        config: SchedulerConfig | None = None,
        worker_id: str = DEFAULT_WORKER_ID,
        clock: Callable[[], datetime] | None = None,
        alert: AlertCallback | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._config = config or SchedulerConfig()
        self._worker_id = worker_id
        self._clock = clock
        self._alert = alert

    # -- 对外 ----------------------------------------------------------------
    async def run_once(self, *, session: AsyncSession | None = None) -> DispatchReport:
        """跑一轮调度。

        传入 ``session`` 时由调用方持有事务（本方法不提交）。
        """
        if session is not None:
            return await self._schedule(session)
        if self._session_factory is None:
            raise RuntimeError("未提供会话工厂：请传入 session 或在构造时给出 session_factory")
        async with self._session_factory() as owned, owned.begin():
            return await self._schedule(owned)

    async def run_forever(
        self,
        *,
        interval_seconds: float | None = None,
        stop_event: asyncio.Event | None = None,
        max_iterations: int | None = None,
    ) -> None:
        """常驻循环，直到 ``stop_event`` 被置位。"""
        interval = (
            interval_seconds if interval_seconds is not None else self._config.poll_interval_seconds
        )
        iterations = 0
        while stop_event is None or not stop_event.is_set():
            report = await self.run_once()
            if report.claimed or report.reclaimed:
                log_event(
                    logger,
                    "scheduler.dispatch_cycle",
                    level=logging.INFO,
                    error_code=None,
                )
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                return
            if stop_event is not None:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval)
                except TimeoutError:
                    continue
            else:
                await asyncio.sleep(interval)

    # -- 内部 ----------------------------------------------------------------
    async def _schedule(self, session: AsyncSession) -> DispatchReport:
        now = self._now()
        queue = TaskQueue(session, config=self._config, clock=self._clock)
        report = DispatchReport()

        # 1. 回收租约到期的任务（宿主崩溃的兜底）
        report.reclaimed = await queue.reclaim_expired(now=now)

        # 2. 抢占
        claimed = await queue.claim(worker_id=self._worker_id, now=now)
        report.claimed = len(claimed)
        report.queue_depth = await queue.queue_depth()

        if not claimed:
            return report

        # 3. 背压判定：时间窗 → 队列深度 → 并发上限
        if not self._config.in_auto_fix_window(now):
            for task in claimed:
                await queue.release(task.id, now=now)
            report.deferred_by_window = len(claimed)
            log_event(
                logger,
                "scheduler.deferred_by_window",
                level=logging.INFO,
                error_code=None,
            )
            return report

        if report.queue_depth > self._config.max_queue_depth:
            for task in claimed:
                await queue.release(task.id, now=now)
            report.deferred_by_depth = len(claimed)
            log_event(
                logger,
                "scheduler.deferred_by_depth",
                level=logging.WARNING,
                error_code="TASK_QUEUE_FULL",
            )
            self._raise_alert(
                "scheduler.deferred_by_depth",
                "TASK_QUEUE_FULL",
                "队列已满，任务继续排队",
            )
            return report

        active = await queue.active_repair_count()
        slots = max(0, self._config.max_concurrent_repairs - active)

        allocator = EnvAllocator(
            session,
            registry=EnvRegistry(session, clock=self._clock),
            queue=queue,
            clock=self._clock,
        )

        latencies: list[float] = []
        for task in claimed:
            if slots <= 0:
                # 并发已满 —— 任务保持「排队中」，不丢弃
                await queue.release(task.id, now=now)
                report.deferred_by_limit += 1
                continue

            result = await allocator.allocate(
                task_id=task.id,
                preferred_type=task.env_type,
            )
            if not result.allocated:
                await queue.release(task.id, now=now)
                report.deferred_by_env += 1
                continue

            slots -= 1
            report.dispatched += 1
            latencies.append(self._latency(task.created_at, now))

        report.latencies = tuple(latencies)
        return report

    def _raise_alert(self, event: str, error_code: str, detail: str) -> None:
        if self._alert is not None:
            self._alert(event, error_code, detail)

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        return datetime.now(UTC)

    @staticmethod
    def _latency(created_at: datetime | None, now: datetime) -> float:
        """任务从就绪（入队）到分配执行环境的延迟（秒）。"""
        if created_at is None:
            return 0.0
        return max(0.0, (now - created_at).total_seconds())


def build_scheduler(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    config: SchedulerConfig | None = None,
    worker_id: str = DEFAULT_WORKER_ID,
) -> SchedulerWorker:
    """装配一个调度器（生产与测试共用同一套装配逻辑）。"""
    return SchedulerWorker(session_factory, config=config, worker_id=worker_id)


__all__ = [
    "DEFAULT_WORKER_ID",
    "AlertCallback",
    "SchedulerWorker",
    "build_scheduler",
]
