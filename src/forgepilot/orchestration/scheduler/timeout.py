"""超时熔断与步数上限（design §5.3 执行安全、§8.4 熔断，Task 20）。

两条熔断触发条件，**任一命中即熔断**：

1. **墙钟超时**：超过 ``tasks.timeout_at``（默认 30min，design §5.3）——
   一个任务不能无限占用执行机。
2. **步数上限**：Agent Loop 迭代次数到顶（design §5.3「步数上限」）。

熔断的语义（design §5.3、§8.5）：

- 任务进入 ``已熔断``，**保留日志与产物** —— 熔断不是失败，
  已经跑出来的证据不能丢。
- **工单仍是「修复中」** —— 熔断是一个轮次没跑完，不是这张单没戏。
  用户可以改派环境后续跑（Task 19 的 ``POST /tasks/{id}/resume``）。
- 产生一条告警，级别由 :func:`forgepilot.domain.notify.rules.level_of_error_code`
  判定（design §7.3）—— **不另起一套分级口径**。

``ENVIRONMENT_UNAVAILABLE`` 与 ``TASK_TIMEOUT`` 都在 design §7.3 的 P2 档
（``level_of_error_code`` 的 :data:`P2_ERROR_CODES`），因此断连与熔断
的告警级别是同一档。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Task
from forgepilot.common.observability.logging import log_event
from forgepilot.domain.events.publisher import TASK_FAILED, EventPublisher
from forgepilot.domain.notify.rules import AlertLevel, level_of_error_code
from forgepilot.orchestration.scheduler.config import Clock, SchedulerConfig
from forgepilot.orchestration.scheduler.queue import TaskQueue

logger = logging.getLogger(__name__)

#: 任务状态 —— 已熔断
TASK_STATUS_CIRCUIT_BROKEN = "已熔断"

#: 熔断的错误码（design §8.2 / §7.3 的 P2 档）
TASK_TIMEOUT_ERROR_CODE = "TASK_TIMEOUT"
TASK_STEP_LIMIT_ERROR_CODE = "TASK_STEP_LIMIT"

#: 正在占用执行机的任务状态 —— 熔断只针对这些状态的任务
RUNNING_TASK_STATUSES = ("执行中", "准备环境", "验证中")


@dataclass(frozen=True)
class CircuitBreakResult:
    """一次熔断判定的结果。"""

    #: 是否熔断了任务
    broken: bool = False
    #: 熔断原因（错误码）
    error_code: str = ""
    #: 告警级别（design §7.3）
    level: AlertLevel = AlertLevel.P3
    #: 受影响的任务数
    affected: int = 0


class TimeoutGuard:
    """墙钟超时与步数上限的判定器。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        config: SchedulerConfig | None = None,
        clock: Clock | None = None,
        queue: TaskQueue | None = None,
    ) -> None:
        self._session = session
        self._config = config or SchedulerConfig()
        self._clock = clock
        self._queue = queue or TaskQueue(session, config=self._config, clock=clock)

    async def sweep(self, *, now: datetime | None = None) -> CircuitBreakResult:
        """扫描并熔断所有超时 / 步数超限的任务。

        「保留日志与产物」在这里体现为：**不删任何东西**，只把任务状态
        改成 ``已熔断`` 并记下原因。产物在对象存储里，日志在沙箱里，
        本模块都不碰。
        """
        moment = now or self._now()

        timed_out = {
            row[0]
            for row in (
                await self._session.execute(
                    select(Task.id).where(
                        Task.status.in_(RUNNING_TASK_STATUSES),
                        Task.timeout_at.is_not(None),
                        Task.timeout_at <= moment,
                    )
                )
            ).all()
        }

        # 步数上限：步数是宿主侧才知道的事实（Agent Loop 迭代了几次），
        # 库里没有这一列 —— 因此由宿主显式上报（``report_step_limit``），
        # 这里只捡起「已上报但还没改状态」的任务。
        step_limited = await self._step_limited_task_ids()

        if not timed_out and not step_limited:
            return CircuitBreakResult()

        # 两类原因各自记自己的错误码 —— 但**告警级别相同**（都是 P2），
        # 因为 design §7.3 把「单任务失败 / 依赖熔断打开」放在同一档。
        if timed_out:
            await self._break(
                timed_out,
                error_code=TASK_TIMEOUT_ERROR_CODE,
                reason="超过墙钟超时",
            )
        if step_limited:
            await self._break(
                step_limited,
                error_code=TASK_STEP_LIMIT_ERROR_CODE,
                reason="达到步数上限",
            )

        error_code = TASK_TIMEOUT_ERROR_CODE if timed_out else TASK_STEP_LIMIT_ERROR_CODE
        level = level_of_error_code(error_code)
        log_event(
            logger,
            "scheduler.circuit_break",
            level=logging.WARNING,
            error_code=error_code,
        )
        return CircuitBreakResult(
            broken=True,
            error_code=error_code,
            level=level,
            affected=len(timed_out) + len(step_limited),
        )

    async def _break(
        self,
        task_ids: set[uuid.UUID],
        *,
        error_code: str,
        reason: str,
    ) -> None:
        """把一批任务熔断（只改状态与原因，不删任何东西）。"""
        if not task_ids:
            return
        await self._session.execute(
            update(Task)
            .where(Task.id.in_(task_ids))
            .values(
                status=TASK_STATUS_CIRCUIT_BROKEN,
                error_code=error_code,
                error_detail={"reason": reason},
                locked_by=None,
                locked_until=None,
                updated_at=func.now(),
            )
        )
        await self._publish_failed(task_ids, error_code=error_code, reason=reason)

    async def _publish_failed(
        self,
        task_ids: set[uuid.UUID],
        *,
        error_code: str,
        reason: str,
    ) -> None:
        """为每个被熔断的任务发一条 ``task.failed`` 事件。

        通知 worker 订阅了它，会按 design §7.3 的分级产生告警 ——
        本模块**不自己分级**：分级只在
        :func:`forgepilot.domain.notify.rules.classify_event` 一处发生。
        """
        publisher = EventPublisher(self._session)
        for task_id in task_ids:
            task = await self._queue.load_task(task_id)
            if task is None:
                continue
            await publisher.publish(
                event_type=TASK_FAILED,
                aggregate_type="ticket",
                aggregate_id=task.ticket_id,
                payload={
                    "ticket_id": str(task.ticket_id),
                    "task_id": str(task_id),
                    "round": task.round_no,
                    "error_code": error_code,
                    "reason": reason,
                },
            )

    async def report_step_limit(self, task_id: uuid.UUID) -> CircuitBreakResult:
        """上报「已达步数上限」→ 立即熔断该任务。

        步数是宿主侧才知道的事实（Agent Loop 迭代了几次），
        库里没有这一列，因此由宿主显式上报。
        """
        await self._break(
            {task_id},
            error_code=TASK_STEP_LIMIT_ERROR_CODE,
            reason="达到步数上限",
        )
        task = await self._queue.load_task(task_id)
        if task is None:
            return CircuitBreakResult()
        level = level_of_error_code(TASK_STEP_LIMIT_ERROR_CODE)
        log_event(
            logger,
            "scheduler.step_limit",
            level=logging.WARNING,
            error_code=TASK_STEP_LIMIT_ERROR_CODE,
            task_id=str(task_id),
        )
        return CircuitBreakResult(
            broken=True,
            error_code=TASK_STEP_LIMIT_ERROR_CODE,
            level=level,
            affected=1,
        )

    async def is_expired(self, task_id: uuid.UUID, *, now: datetime | None = None) -> bool:
        """该任务是否已超时。"""
        moment = now or self._now()
        row = (
            await self._session.execute(select(Task.timeout_at).where(Task.id == task_id))
        ).one_or_none()
        if row is None or row[0] is None:
            return False
        return bool(row[0] <= moment)

    async def _step_limited_task_ids(self) -> set[uuid.UUID]:
        """找出已上报步数超限、但还没被改状态的任务。

        步数上限由宿主显式上报（``report_step_limit``），因此这一步只查
        「已被标成步数超限、但还没被改状态」的任务。
        """
        rows = (
            await self._session.execute(
                select(Task.id).where(
                    Task.status.in_(RUNNING_TASK_STATUSES),
                    Task.error_code == TASK_STEP_LIMIT_ERROR_CODE,
                )
            )
        ).all()
        return {row[0] for row in rows}

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        return datetime.now(UTC)


__all__ = [
    "RUNNING_TASK_STATUSES",
    "TASK_STATUS_CIRCUIT_BROKEN",
    "TASK_STEP_LIMIT_ERROR_CODE",
    "TASK_TIMEOUT_ERROR_CODE",
    "CircuitBreakResult",
    "TimeoutGuard",
]
