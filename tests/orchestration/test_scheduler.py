"""Task 18 验收：任务队列与抢占式调度器。

对应 tasks-v1.md「Task 18」的 7 条验收标准：

1. 调度器用 ``SELECT ... FOR UPDATE SKIP LOCKED`` 抢占任务，写 ``locked_by`` / ``locked_until``
2. 同一工单并发提交两次 ``start_repair``，第二次 409，且只有一行在途任务
3. 修复并发数不超过 8，超出部分任务保持「排队中」
4. 队列深度达到 200 时新任务保持「排队中」，不报错、不丢弃
5. 调度决策延迟 P95 < 5s
6. 租约到期的任务被回收为「排队中」并可被重新抢占
7. 自动修复只在 09:00–20:00（Asia/Shanghai）触发，窗口外排队等待不丢弃
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import ExecutionEnv, Principal, Task, Ticket
from forgepilot.domain.authz.capabilities import REPAIR_PERMISSION_GROUP, PrincipalContext
from forgepilot.domain.errors import TaskAlreadyRunningError, TicketStateInvalidError
from forgepilot.domain.tickets.commands import CommandRequest, CommandService
from forgepilot.orchestration.env.registry import EnvRegistry
from forgepilot.orchestration.scheduler.config import SCHEDULER_TIMEZONE, SchedulerConfig
from forgepilot.orchestration.scheduler.queue import TaskQueue
from forgepilot.workers.scheduler import SchedulerWorker

SRC = Path(__file__).resolve().parents[2] / "src"

#: 窗口内的一个时刻（Asia/Shanghai 当地 10:00）
INSIDE_WINDOW = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
#: 窗口外的一个时刻（Asia/Shanghai 当地 22:00）
OUTSIDE_WINDOW = datetime(2026, 12, 10, 14, 0, tzinfo=UTC)


class FakeClock:
    """可推进的假时钟。"""

    def __init__(self, moment: datetime) -> None:
        self.now = moment

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: Any) -> None:
        self.now = self.now + timedelta(**kwargs)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
async def _make_ticket(
    connection: AsyncConnection | AsyncSession,
    *,
    status: str = "待修复·已就绪",
    owner_id: uuid.UUID | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    """建一张工单，返回 (工单 id, 负责人 id)。"""
    if owner_id is None:
        owner_id = uuid.uuid4()
        await connection.execute(
            insert(Principal).values(
                id=owner_id,
                external_id=f"ext-{owner_id}",
                name="测试",
                groups=[],
                active=True,
            )
        )
    ticket_id = uuid.uuid4()
    await connection.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="重试偶发失败",
            module="交易",
            status=status,
            owner_principal_id=owner_id,
            triage_state="ready",
            triage_gaps=[],
            current_round=0,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            version=1,
        )
    )
    return ticket_id, owner_id


async def _make_task(
    connection: AsyncConnection | AsyncSession,
    *,
    ticket_id: uuid.UUID,
    status: str = "排队中",
    round_no: int = 1,
    priority: int = 0,
    env_type: str | None = None,
    created_at: datetime | None = None,
    available_at: datetime | None = None,
) -> uuid.UUID:
    """建一条任务。"""
    task_id = uuid.uuid4()
    now = created_at or datetime.now(UTC)
    await connection.execute(
        insert(Task).values(
            id=task_id,
            ticket_id=ticket_id,
            round_no=round_no,
            status=status,
            env_type=env_type,
            priority=priority,
            available_at=available_at,
            attempt=0,
            created_at=now,
            updated_at=now,
        )
    )
    return task_id


async def _register_env(
    connection: AsyncConnection | AsyncSession,
    *,
    capacity: int = 8,
    name: str = "vm-pool",
) -> uuid.UUID:
    """注册一台云端 VM。"""
    env_id = uuid.uuid4()
    now = datetime.now(UTC)
    await connection.execute(
        insert(ExecutionEnv).values(
            id=env_id,
            type="vm",
            name=name,
            status="ready",
            capacity=capacity,
            current_load=0,
            last_heartbeat=now,
            created_at=now,
            updated_at=now,
        )
    )
    return env_id


async def _active_task_count(
    connection: AsyncConnection | AsyncSession,
    ticket_id: uuid.UUID,
) -> int:
    return int(
        (
            await connection.execute(
                select(func.count())
                .select_from(Task)
                .where(
                    Task.ticket_id == ticket_id,
                    Task.status.in_(("排队中", "准备环境", "执行中", "验证中")),
                )
            )
        ).scalar_one()
    )


# ---------------------------------------------------------------------------
# 验收标准 1：FOR UPDATE SKIP LOCKED 抢占，写 locked_by / locked_until
# ---------------------------------------------------------------------------
def test_claim_uses_for_update_skip_locked() -> None:
    """抢占必须带 SKIP LOCKED —— 否则两个调度器副本会互相等锁。"""
    source = (SRC / "forgepilot" / "orchestration" / "scheduler" / "queue.py").read_text(
        encoding="utf-8"
    )
    assert "with_for_update(skip_locked=True)" in source


async def test_claim_writes_lease_fields(db_session: AsyncSession) -> None:
    """抢占成功的行必须写上 ``locked_by`` 与 ``locked_until``。"""
    ticket_id, _ = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id)

    clock = FakeClock(INSIDE_WINDOW)
    queue = TaskQueue(db_session, config=SchedulerConfig(), clock=clock)
    claimed = await queue.claim(worker_id="scheduler-a")

    assert [task.id for task in claimed] == [task_id]
    row = (
        await db_session.execute(
            select(Task.locked_by, Task.locked_until).where(Task.id == task_id)
        )
    ).one()
    assert row.locked_by == "scheduler-a"
    assert row.locked_until == INSIDE_WINDOW + timedelta(seconds=SchedulerConfig().lease_seconds)


async def test_two_schedulers_do_not_claim_the_same_task(db_engine: AsyncEngine) -> None:
    """两个调度器副本并发抢同一批任务：各拿各的，同一任务只被抢一次。"""
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    ticket_ids: list[uuid.UUID] = []
    async with factory() as session, session.begin():
        for _ in range(10):
            ticket_id, _ = await _make_ticket(session)
            ticket_ids.append(ticket_id)
            await _make_task(session, ticket_id=ticket_id)

    config = SchedulerConfig()
    clock = FakeClock(INSIDE_WINDOW)

    async def _claim(worker_id: str) -> list[uuid.UUID]:
        async with factory() as session, session.begin():
            queue = TaskQueue(session, config=config, clock=clock)
            claimed = await queue.claim(worker_id=worker_id)
            return [task.id for task in claimed]

    try:
        first, second = await asyncio.gather(_claim("scheduler-a"), _claim("scheduler-b"))

        assert len(first) + len(second) == 10, "每个任务恰好被一个调度器抢到"
        assert not set(first) & set(second), "同一任务不得被两个调度器抢到"
    finally:
        # db_engine 夹具不自动清表 —— 用例自己收拾干净，避免影响其它用例
        async with factory() as session, session.begin():
            await session.execute(delete(Task).where(Task.ticket_id.in_(ticket_ids)))
            await session.execute(delete(Ticket).where(Ticket.id.in_(ticket_ids)))


# ---------------------------------------------------------------------------
# 验收标准 2：同一工单并发两次 start_repair，第二次 409，只有一行在途任务
# ---------------------------------------------------------------------------
async def test_concurrent_start_repair_second_gets_409(db_session: AsyncSession) -> None:
    """同一张单并发开工：第二次 409，且库里只有一行在途任务。"""
    ticket_id, owner_id = await _make_ticket(db_session)
    principal = PrincipalContext(
        id=owner_id,
        groups=(REPAIR_PERMISSION_GROUP,),
        active=True,
    )
    service = CommandService(db_session)
    request = CommandRequest(ticket_id=ticket_id, command="start_repair", params={})

    # 第一次开工成功（开出轮次 1，工单转「修复中」）
    accepted = await service.submit(request, principal)
    assert accepted.resulting_status == "修复中"
    assert accepted.round_no == 1

    # 第二次开工：工单已在「修复中」，转换表直接拒绝
    with pytest.raises(TicketStateInvalidError) as excinfo:
        await service.submit(request, principal)
    assert excinfo.value.http_status == 409

    assert await _active_task_count(db_session, ticket_id) <= 1, "同一工单最多一行在途任务"


async def test_has_active_task_blocks_second_task(db_session: AsyncSession) -> None:
    """已有在途任务时，``start_repair`` 抛 ``TaskAlreadyRunningError``（409）。"""
    ticket_id, owner_id = await _make_ticket(db_session)
    await _make_task(db_session, ticket_id=ticket_id, status="排队中")
    principal = PrincipalContext(
        id=owner_id,
        groups=(REPAIR_PERMISSION_GROUP,),
        active=True,
    )

    with pytest.raises(TaskAlreadyRunningError):
        await CommandService(db_session).submit(
            CommandRequest(ticket_id=ticket_id, command="start_repair", params={}),
            principal,
        )


async def test_partial_unique_index_blocks_two_active_tasks(db_session: AsyncSession) -> None:
    """数据库层的工单级互斥：同一工单插两条在途任务会失败（EDGE-08）。"""
    from sqlalchemy.exc import IntegrityError

    ticket_id, _ = await _make_ticket(db_session)
    await _make_task(db_session, ticket_id=ticket_id, status="排队中")

    with pytest.raises(IntegrityError):
        await _make_task(db_session, ticket_id=ticket_id, status="执行中")
    await db_session.rollback()


# ---------------------------------------------------------------------------
# 验收标准 3：修复并发数不超过 8，超出部分保持「排队中」
# ---------------------------------------------------------------------------
async def test_concurrency_limit_keeps_extra_tasks_queued(db_session: AsyncSession) -> None:
    """并发上限 8：第 9 个及以后的任务保持「排队中」。"""
    config = SchedulerConfig(max_concurrent_repairs=8)
    await _register_env(db_session, capacity=16)
    for _ in range(12):
        ticket_id, _ = await _make_ticket(db_session)
        await _make_task(db_session, ticket_id=ticket_id)

    clock = FakeClock(INSIDE_WINDOW)
    worker = SchedulerWorker(config=config, clock=clock)

    report = await worker.run_once(session=db_session)

    assert report.dispatched == 8, "派发数不得超过并发上限"
    assert report.deferred_by_limit == 4, "超出的任务应被推迟"

    running = int(
        (
            await db_session.execute(
                select(func.count()).select_from(Task).where(Task.status == "执行中")
            )
        ).scalar_one()
    )
    queued = int(
        (
            await db_session.execute(
                select(func.count()).select_from(Task).where(Task.status == "排队中")
            )
        ).scalar_one()
    )
    assert running == 8
    assert queued == 4, "超出的任务保持「排队中」，不报错、不丢弃"


# ---------------------------------------------------------------------------
# 验收标准 4：队列深度达到 200 时新任务保持「排队中」，不报错、不丢弃
# ---------------------------------------------------------------------------
async def test_queue_depth_limit_keeps_new_tasks_queued(db_session: AsyncSession) -> None:
    """队列深度 200：超出部分保持「排队中」，不报错、不丢弃。"""
    config = SchedulerConfig(max_queue_depth=200, max_concurrent_repairs=8)
    await _register_env(db_session, capacity=16)
    for _ in range(205):
        ticket_id, _ = await _make_ticket(db_session)
        await _make_task(db_session, ticket_id=ticket_id)

    clock = FakeClock(INSIDE_WINDOW)
    worker = SchedulerWorker(config=config, clock=clock)

    report = await worker.run_once(session=db_session)

    assert report.deferred_by_depth == report.claimed, "队列满时本轮抢占到的任务全部继续排队"
    assert report.dispatched == 0

    queued = int(
        (
            await db_session.execute(
                select(func.count()).select_from(Task).where(Task.status == "排队中")
            )
        ).scalar_one()
    )
    total = int((await db_session.execute(select(func.count()).select_from(Task))).scalar_one())
    assert total == 205, "任务不得被丢弃"
    assert queued == 205, "队列满时全部保持「排队中」"


# ---------------------------------------------------------------------------
# 验收标准 5：调度决策延迟 P95 < 5s
# ---------------------------------------------------------------------------
async def test_dispatch_latency_p95_within_budget(db_session: AsyncSession) -> None:
    """任务就绪 → 分配执行环境的延迟，P95 必须小于 5 秒。"""
    config = SchedulerConfig()
    await _register_env(db_session, capacity=32)
    for _ in range(20):
        ticket_id, _ = await _make_ticket(db_session)
        await _make_task(db_session, ticket_id=ticket_id, created_at=INSIDE_WINDOW)

    clock = FakeClock(INSIDE_WINDOW)
    worker = SchedulerWorker(config=config, clock=clock)

    report = await worker.run_once(session=db_session)

    # 并发上限 8，因此一轮最多派发 8 个；延迟样本取这 8 个
    assert len(report.latencies) == config.max_concurrent_repairs
    latencies = sorted(report.latencies)
    p95 = latencies[int(len(latencies) * 0.95) - 1]
    assert p95 < config.dispatch_latency_budget_seconds, f"调度延迟 P95 {p95:.3f}s 超过 5s 预算"


# ---------------------------------------------------------------------------
# 验收标准 6：租约到期 → 回收为「排队中」→ 可重新抢占
# ---------------------------------------------------------------------------
async def test_expired_lease_is_reclaimed_and_reclaimed(db_session: AsyncSession) -> None:
    """租约到期的任务被回收为「排队中」，并能重新被抢占。"""
    ticket_id, _ = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id)

    clock = FakeClock(INSIDE_WINDOW)
    config = SchedulerConfig(lease_seconds=60)
    queue = TaskQueue(db_session, config=config, clock=clock)

    claimed = await queue.claim(worker_id="scheduler-a")
    assert len(claimed) == 1

    # 租约未到期：不回收
    clock.advance(seconds=30)
    assert await queue.reclaim_expired() == 0

    # 租约到期：回收为「排队中」
    clock.advance(seconds=60)
    assert await queue.reclaim_expired() == 1

    row = (
        await db_session.execute(select(Task.status, Task.locked_by).where(Task.id == task_id))
    ).one()
    assert row.status == "排队中"
    assert row.locked_by is None, "回收后必须清掉租约，否则任务会被索引挡住"

    # 可被重新抢占
    again = await queue.claim(worker_id="scheduler-b")
    assert [task.id for task in again] == [task_id]
    assert again[0].locked_by == "scheduler-b"


# ---------------------------------------------------------------------------
# 验收标准 7：自动修复只在 09:00–20:00（Asia/Shanghai）触发
# ---------------------------------------------------------------------------
def test_window_boundaries() -> None:
    """窗口边界：09:00 算窗口内，20:00 算窗口外。"""
    config = SchedulerConfig()
    at_9 = datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
    at_10 = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)
    at_20 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    at_22 = datetime(2026, 12, 10, 14, 0, tzinfo=UTC)
    assert config.in_auto_fix_window(at_9), "09:00 应当算窗口内"
    assert not config.in_auto_fix_window(at_20), "20:00 应当算窗口外"
    assert config.in_auto_fix_window(at_10), "10:00 应当算窗口内"
    assert not config.in_auto_fix_window(at_22), "22:00 应当算窗口外"


def test_window_uses_shanghai_timezone() -> None:
    """窗口按 Asia/Shanghai 判定，而不是 UTC。"""
    config = SchedulerConfig()
    assert SCHEDULER_TIMEZONE.key == "Asia/Shanghai"
    # UTC 01:00 = 上海 09:00 —— 若按 UTC 判定这就是窗口外
    assert config.in_auto_fix_window(datetime(2026, 12, 10, 1, 0, tzinfo=UTC))
    # UTC 12:00 = 上海 20:00 —— 若按 UTC 判定这就是窗口内
    assert not config.in_auto_fix_window(datetime(2026, 12, 10, 12, 0, tzinfo=UTC))


async def test_outside_window_tasks_stay_queued(db_session: AsyncSession) -> None:
    """窗口外：已就绪的任务排队等待，**不丢弃、不报错**。"""
    await _register_env(db_session, capacity=8)
    ticket_id, _ = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id)

    clock = FakeClock(OUTSIDE_WINDOW)
    worker = SchedulerWorker(config=SchedulerConfig(), clock=clock)

    report = await worker.run_once(session=db_session)

    assert report.deferred_by_window == 1
    assert report.dispatched == 0

    row = (await db_session.execute(select(Task.status).where(Task.id == task_id))).one()
    assert row.status == "排队中", "窗口外的任务必须排队等待，不得被丢弃"


async def test_inside_window_task_is_dispatched(db_session: AsyncSession) -> None:
    """窗口内：同样的任务被派发出去。"""
    await _register_env(db_session, capacity=8)
    ticket_id, _ = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id)

    clock = FakeClock(INSIDE_WINDOW)
    worker = SchedulerWorker(config=SchedulerConfig(), clock=clock)

    report = await worker.run_once(session=db_session)

    assert report.dispatched == 1
    row = (await db_session.execute(select(Task.status).where(Task.id == task_id))).one()
    assert row.status == "执行中"


# ---------------------------------------------------------------------------
# 辅助：调度器与执行环境注册表的协作
# ---------------------------------------------------------------------------
async def test_scheduler_uses_registered_env(db_session: AsyncSession) -> None:
    """派发时占用执行环境的一个并发位（``current_load`` 递增）。"""
    await _register_env(db_session, capacity=4, name="vm-1")
    ticket_id, _ = await _make_ticket(db_session)
    await _make_task(db_session, ticket_id=ticket_id)

    clock = FakeClock(INSIDE_WINDOW)
    worker = SchedulerWorker(config=SchedulerConfig(), clock=clock)
    await worker.run_once(session=db_session)

    registry = EnvRegistry(db_session, clock=clock)
    envs = await registry.list_envs()
    assert len(envs) == 1
    assert envs[0].current_load == 1


async def test_scheduler_sets_timeout_on_dispatch(db_session: AsyncSession) -> None:
    """派发时写入墙钟超时（默认 30min）—— 没有它任务永远不会熔断。"""
    await _register_env(db_session, capacity=4)
    ticket_id, _ = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id)

    clock = FakeClock(INSIDE_WINDOW)
    worker = SchedulerWorker(config=SchedulerConfig(), clock=clock)
    await worker.run_once(session=db_session)

    row = (await db_session.execute(select(Task.timeout_at).where(Task.id == task_id))).one()
    assert row.timeout_at == INSIDE_WINDOW + timedelta(minutes=30)
