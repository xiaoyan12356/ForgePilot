"""任务队列：抢占、回收、派发（design ADR-006 / §6.3，Task 18）。

``tasks`` 表即队列（ADR-006）。本模块只做队列语义，**不碰工单状态** ——
工单状态由 :mod:`forgepilot.domain.tickets.state_machine` 独占写入口负责。

四条硬约束：

1. **抢占用 ``FOR UPDATE SKIP LOCKED``**：多个调度器副本各抢各的，互不阻塞
   （design §1.5「调度器 × 2」）。
2. **工单级互斥靠数据库兜底**：``uq_tasks_active_ticket`` 部分唯一索引保证
   同一张单同时最多一个在途任务（EDGE-08）。调度器**不自己判**互斥 ——
   自己判就有竞态窗口，索引才是唯一可靠的互斥点。
3. **并发上限与队列深度都表现为「继续排队」**：超出上限或队列已满时，
   任务**保持「排队中」**，既不报错也不丢弃（design §6.3、EDGE-20）。
4. **租约到期即回收**：宿主进程被 ``kill -9`` 后，它持有的任务不会永远卡住
   —— 租约到期后回收为「排队中」，可被重新抢占（design §7.6「租约回收机制」）。

领域层只返回 dataclass 记录（不返回 ORM 实体）—— 绑在连接上的会话返回
ORM 实体时，实体属性访问会失败。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Task
from forgepilot.orchestration.scheduler.config import Clock, SchedulerConfig

#: 在途任务的状态（EDGE-08 工单级互斥，与
#: :data:`forgepilot.domain.delivery.merge_gate.ACTIVE_TASK_STATUSES` 同口径）
ACTIVE_TASK_STATUSES = ("排队中", "准备环境", "执行中", "验证中")

#: 任务已「离开队列」的状态 —— 不再参与并发计数
TERMINAL_TASK_STATUSES = (
    "已产出交付物",
    "已结束",
    "暂停中",
    "环境不可用",
    "失败",
    "已中止",
    "已熔断",
)


@dataclass(frozen=True)
class ClaimedTask:
    """被抢占的一条任务。

    字段是**显式列投影**的结果，不是 ORM 实体 —— 领域层不得返回 ORM 实体。
    """

    id: uuid.UUID
    ticket_id: uuid.UUID
    round_no: int
    status: str
    env_type: str | None
    env_id: uuid.UUID | None
    priority: int
    attempt: int
    timeout_at: datetime | None
    current_step: str | None
    trace_id: str | None
    locked_by: str | None
    locked_until: datetime | None
    #: 入队时刻 —— 调度决策延迟（任务就绪 → 分配执行环境）的计算依据
    created_at: datetime | None = None


@dataclass
class DispatchReport:
    """一轮调度的结果（调度过程中累加）。"""

    #: 抢占到的任务数
    claimed: int = 0
    #: 实际派发出去的任务数（分配到执行环境）
    dispatched: int = 0
    #: 因并发上限而**继续排队**的任务数
    deferred_by_limit: int = 0
    #: 因队列已满而**继续排队**的任务数
    deferred_by_depth: int = 0
    #: 因执行环境不足而继续排队的任务数
    deferred_by_env: int = 0
    #: 因不在自动修复时间窗内而继续排队的任务数
    deferred_by_window: int = 0
    #: 回收（租约到期）的任务数
    reclaimed: int = 0
    #: 队列当前深度（排队中的任务数）
    queue_depth: int = 0
    #: 调度决策延迟（秒）—— 任务就绪 → 分配执行环境
    latencies: tuple[float, ...] = ()

    @property
    def ok(self) -> bool:
        """本轮没有失败（本模块的失败表现为「继续排队」，不抛异常）。"""
        return True


@dataclass(frozen=True)
class _TaskRow:
    """抢占前的任务行快照（用于计算延迟与写回）。"""

    id: uuid.UUID
    ticket_id: uuid.UUID
    round_no: int
    status: str
    env_type: str | None
    env_id: uuid.UUID | None
    priority: int
    attempt: int
    timeout_at: datetime | None
    current_step: str | None
    trace_id: str | None
    locked_by: str | None
    locked_until: datetime | None
    created_at: datetime | None
    available_at: datetime | None


class TaskQueue:
    """``tasks`` 表队列的领域操作集。

    ``clock`` 可注入 —— 测试用假时钟驱动租约到期与时间窗判定，
    不必真的等待。
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        config: SchedulerConfig | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._session = session
        self._config = config or SchedulerConfig()
        self._clock = clock

    # -- 对外 ----------------------------------------------------------------
    async def reclaim_expired(self, *, now: datetime | None = None) -> int:
        """回收租约到期的任务：回到「排队中」，可被重新抢占。

        宿主进程被 ``kill -9`` 时不会释放租约 —— 租约到期就是唯一的兜底。
        因此回收时**必须清掉** ``locked_by`` / ``locked_until``，
        否则任务会被同一条 ``ix_tasks_locked_until`` 索引继续挡住。

        返回回收的任务数。
        """
        return len(await self.reclaim_expired_ids(now=now))

    async def reclaim_expired_ids(self, *, now: datetime | None = None) -> list[uuid.UUID]:
        """回收租约到期的任务，返回**被回收的任务 id 列表**。

        返回 id 而不是个数，是因为续跑需要知道**哪些**任务被回收了 ——
        只有这些任务才是「宿主崩溃后需要重新派发」的，其余排队任务与本次
        恢复无关。
        """
        moment = now or self._now()
        rows = (
            await self._session.execute(
                select(Task.id).where(
                    Task.status.in_(ACTIVE_TASK_STATUSES),
                    Task.locked_until.is_not(None),
                    Task.locked_until <= moment,
                )
            )
        ).all()
        expired_ids = [row[0] for row in rows]
        if not expired_ids:
            return []
        await self._session.execute(
            update(Task)
            .where(Task.id.in_(expired_ids))
            .values(
                status="排队中",
                locked_by=None,
                locked_until=None,
                available_at=moment,
                updated_at=func.now(),
            )
        )
        return expired_ids

    async def queue_depth(self) -> int:
        """当前队列深度（排队中的任务数）。"""
        return int(
            (
                await self._session.execute(
                    select(func.count()).select_from(Task).where(Task.status == "排队中")
                )
            ).scalar_one()
        )

    async def active_repair_count(self) -> int:
        """当前在途的修复任务数（用于并发上限判定）。

        只数「执行中」「准备环境」「验证中」—— 「排队中」是等待，
        不占用执行机，因此不算并发。
        """
        return int(
            (
                await self._session.execute(
                    select(func.count())
                    .select_from(Task)
                    .where(Task.status.in_(("执行中", "准备环境", "验证中")))
                )
            ).scalar_one()
        )

    async def claim(
        self,
        *,
        worker_id: str,
        limit: int | None = None,
        now: datetime | None = None,
    ) -> list[ClaimedTask]:
        """抢占一批「排队中」的任务并写入租约。

        抢占用 ``FOR UPDATE SKIP LOCKED`` —— 两个调度器副本并发抢同一批任务时，
        各拿各的，不会互相等锁。

        **已持有有效租约的任务不会被再次抢占**：``SKIP LOCKED`` 只在
        **并发事务**期间起作用；前一个调度器提交后，任务仍是「排队中」，
        没有租约过滤就会被后一个调度器重复抢走。因此过滤条件里必须带上
        「没有租约，或租约已过期」。

        排序按 ``(priority DESC, created_at ASC)``：优先级高的先走，
        同优先级先到先得 —— 避免队头阻塞。

        抢占后任务状态仍是「排队中」（不改状态），只写 ``locked_by`` /
        ``locked_until`` —— 这样「被抢到但还没派发」的任务仍然算在队列深度里，
        不会因为调度器崩溃而凭空消失。
        """
        moment = now or self._now()
        batch = limit if limit is not None else self._config.claim_batch_size
        if batch <= 0:
            return []

        rows = (
            await self._session.execute(
                select(
                    Task.id,
                    Task.ticket_id,
                    Task.round_no,
                    Task.status,
                    Task.env_type,
                    Task.env_id,
                    Task.priority,
                    Task.attempt,
                    Task.timeout_at,
                    Task.current_step,
                    Task.trace_id,
                    Task.locked_by,
                    Task.locked_until,
                    Task.created_at,
                    Task.available_at,
                )
                .where(
                    Task.status == "排队中",
                    (Task.available_at.is_(None)) | (Task.available_at <= moment),
                    (Task.locked_until.is_(None)) | (Task.locked_until <= moment),
                )
                .order_by(Task.priority.desc(), Task.created_at.asc())
                .limit(batch)
                .with_for_update(skip_locked=True)
            )
        ).all()

        if not rows:
            return []

        ids = [row.id for row in rows]
        await self._session.execute(
            update(Task)
            .where(Task.id.in_(ids))
            .values(
                locked_by=worker_id,
                locked_until=moment + self._config.lease_duration,
                updated_at=func.now(),
            )
        )

        return [
            ClaimedTask(
                id=row.id,
                ticket_id=row.ticket_id,
                round_no=row.round_no,
                status=row.status,
                env_type=row.env_type,
                env_id=row.env_id,
                priority=row.priority,
                attempt=row.attempt,
                timeout_at=row.timeout_at,
                current_step=row.current_step,
                trace_id=row.trace_id,
                locked_by=worker_id,
                locked_until=moment + self._config.lease_duration,
                created_at=row.created_at,
            )
            for row in rows
        ]

    async def release(self, task_id: uuid.UUID, *, now: datetime | None = None) -> None:
        """释放租约（任务回到「排队中」，等待重新派发）。

        派发失败（环境不可用、窗口外）时用这个把任务放回队列。
        """
        moment = now or self._now()
        await self._session.execute(
            update(Task)
            .where(Task.id == task_id, Task.status == "排队中")
            .values(
                locked_by=None,
                locked_until=None,
                available_at=moment,
                updated_at=func.now(),
            )
        )

    async def mark_running(
        self,
        task_id: uuid.UUID,
        *,
        env_type: str,
        env_id: uuid.UUID | None,
        timeout_at: datetime | None,
        now: datetime | None = None,
    ) -> None:
        """把任务推进到「执行中」，并写上执行环境与墙钟超时。

        ``timeout_at`` 是熔断依据（EDGE-07）—— 没写超时时间的任务
        永远不会熔断，因此这里必须写。
        """
        await self._session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(
                status="执行中",
                env_type=env_type,
                env_id=env_id,
                timeout_at=timeout_at,
                locked_by=None,
                locked_until=None,
                updated_at=func.now(),
            )
        )

    async def mark_status(self, task_id: uuid.UUID, status: str) -> None:
        """把任务改成给定状态（并清掉租约）。"""
        await self._session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(status=status, locked_by=None, locked_until=None, updated_at=func.now())
        )

    async def touch_lease(self, task_id: uuid.UUID, *, now: datetime | None = None) -> datetime:
        """续租：把 ``locked_until`` 往后推。

        长任务靠续租活着；不续租则会在租约到期后被回收 —— 这是刻意的：
        宿主进程崩溃时租约自然到期，任务自动回队列。
        """
        moment = now or self._now()
        until = moment + self._config.lease_duration
        await self._session.execute(
            update(Task).where(Task.id == task_id).values(locked_until=until, updated_at=func.now())
        )
        return until

    async def load_task(self, task_id: uuid.UUID) -> _TaskRow | None:
        """读一条任务的完整行快照（显式列投影，不是 ORM 实体）。"""
        row = (
            await self._session.execute(
                select(
                    Task.id,
                    Task.ticket_id,
                    Task.round_no,
                    Task.status,
                    Task.env_type,
                    Task.env_id,
                    Task.priority,
                    Task.attempt,
                    Task.timeout_at,
                    Task.current_step,
                    Task.trace_id,
                    Task.locked_by,
                    Task.locked_until,
                    Task.created_at,
                    Task.available_at,
                ).where(Task.id == task_id)
            )
        ).one_or_none()
        if row is None:
            return None
        return _TaskRow(
            id=row.id,
            ticket_id=row.ticket_id,
            round_no=row.round_no,
            status=row.status,
            env_type=row.env_type,
            env_id=row.env_id,
            priority=row.priority,
            attempt=row.attempt,
            timeout_at=row.timeout_at,
            current_step=row.current_step,
            trace_id=row.trace_id,
            locked_by=row.locked_by,
            locked_until=row.locked_until,
            created_at=row.created_at,
            available_at=row.available_at,
        )

    async def ensure_timeout(
        self,
        task_id: uuid.UUID,
        *,
        now: datetime | None = None,
    ) -> datetime | None:
        """给任务补上墙钟超时（若尚未设置）。

        返回最终生效的 ``timeout_at``。已经在跑的任务不该被改超时时间，
        因此只有 ``timeout_at IS NULL`` 时才写。
        """
        moment = now or self._now()
        row = await self.load_task(task_id)
        if row is None:
            return None
        if row.timeout_at is not None:
            return row.timeout_at
        deadline = moment + self._config.default_timeout
        await self._session.execute(
            update(Task)
            .where(Task.id == task_id, Task.timeout_at.is_(None))
            .values(timeout_at=deadline, updated_at=func.now())
        )
        return deadline

    # -- 内部 ----------------------------------------------------------------
    def _now(self) -> datetime:
        """当前时刻（UTC）。``clock`` 可注入 —— 测试用假时钟。"""
        if self._clock is not None:
            return self._clock()
        return datetime.now(UTC)


__all__ = [
    "ACTIVE_TASK_STATUSES",
    "TERMINAL_TASK_STATUSES",
    "ClaimedTask",
    "DispatchReport",
    "TaskQueue",
]
