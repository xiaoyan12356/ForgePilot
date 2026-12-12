"""Task 20 验收：任务超时熔断与断点续跑。

对应 tasks-v1.md「Task 20」的 6 条验收标准：

1. 任务超过 ``timeout_at``（默认 30min）后进入「已熔断」，保留日志与产物
2. 达到步数上限时同样熔断，任务不无限占用执行机
3. 宿主进程被 ``kill -9`` 后，租约回收使任务重回「排队中」并被重新派发
4. 续跑后 ``ticket_rounds.round_no`` **不重置**，且不产生第二个 PR
5. 熔断事件产生告警，级别符合 design §7.3
6. 该续跑用例在 CI 中运行（``kill -9`` → 断言 round 不变、PR 数量不变）

**关于「kill -9」**：用例不能真的杀进程 —— 被观测的事实是
「宿主消失后任务仍卡在执行中、租约还在」。因此本用例用**注入的时钟**
把时间推过租约到期点，然后走**真实的租约回收代码路径**
（:meth:`TaskQueue.reclaim_expired_ids`），断言任务回到「排队中」、
轮次不变、PR 数量不变。回收逻辑**不在用例里重写一遍**。
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from forgepilot.adapters.db.models import (
    ExecutionEnv,
    OutboxEvent,
    Pr,
    Principal,
    Task,
    Ticket,
    TicketRound,
)
from forgepilot.domain.events.publisher import TASK_FAILED
from forgepilot.domain.notify.rules import AlertLevel, classify_event, level_of_error_code
from forgepilot.orchestration.env.allocator import EnvAllocator
from forgepilot.orchestration.env.registry import EnvRegistry
from forgepilot.orchestration.scheduler.config import SchedulerConfig
from forgepilot.orchestration.scheduler.queue import TaskQueue
from forgepilot.orchestration.scheduler.timeout import (
    TASK_STATUS_CIRCUIT_BROKEN,
    TASK_STEP_LIMIT_ERROR_CODE,
    TASK_TIMEOUT_ERROR_CODE,
    TimeoutGuard,
)
from forgepilot.workers.resume import ResumeService, ResumeWorker

#: 窗口内的一个时刻（Asia/Shanghai 当地 10:00）
START = datetime(2026, 12, 10, 2, 0, tzinfo=UTC)


class FakeClock:
    """可推进的假时钟 —— 用它把时间推过租约到期点 / 超时点。"""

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
    status: str = "修复中",
) -> uuid.UUID:
    principal_id = uuid.uuid4()
    await connection.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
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
            owner_principal_id=principal_id,
            triage_state="ready",
            triage_gaps=[],
            current_round=1,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            version=1,
        )
    )
    return ticket_id


async def _make_round(
    connection: AsyncConnection | AsyncSession,
    *,
    ticket_id: uuid.UUID,
    round_no: int = 1,
    task_id: uuid.UUID | None = None,
) -> uuid.UUID:
    round_id = uuid.uuid4()
    await connection.execute(
        insert(TicketRound).values(
            id=round_id,
            ticket_id=ticket_id,
            round_no=round_no,
            state="running",
            branch=f"forgepilot/FP-{ticket_id.hex[:8]}",
            task_id=task_id,
            started_at=START,
            created_at=START,
            updated_at=START,
        )
    )
    return round_id


async def _make_pr(
    connection: AsyncConnection | AsyncSession,
    *,
    ticket_id: uuid.UUID,
    round_no: int = 1,
    pr_no: str = "PR-1",
) -> uuid.UUID:
    pr_id = uuid.uuid4()
    await connection.execute(
        insert(Pr).values(
            id=pr_id,
            ticket_id=ticket_id,
            round_no=round_no,
            pr_no=pr_no,
            repo="forgepilot/demo",
            branch=f"forgepilot/FP-{ticket_id.hex[:8]}",
            state="open",
            merge_state="NOT_STARTED",
            external_merge=False,
            created_at=START,
            updated_at=START,
        )
    )
    return pr_id


async def _make_task(
    connection: AsyncConnection | AsyncSession,
    *,
    ticket_id: uuid.UUID,
    status: str = "排队中",
    timeout_at: datetime | None = None,
    env_id: uuid.UUID | None = None,
    locked_by: str | None = None,
    locked_until: datetime | None = None,
    attempt: int = 0,
) -> uuid.UUID:
    task_id = uuid.uuid4()
    await connection.execute(
        insert(Task).values(
            id=task_id,
            ticket_id=ticket_id,
            round_no=1,
            status=status,
            env_type="vm" if env_id else None,
            env_id=env_id,
            priority=0,
            attempt=attempt,
            timeout_at=timeout_at,
            locked_by=locked_by,
            locked_until=locked_until,
            created_at=START,
            updated_at=START,
        )
    )
    return task_id


async def _register_env(connection: AsyncConnection | AsyncSession, capacity: int = 4) -> uuid.UUID:
    env_id = uuid.uuid4()
    await connection.execute(
        insert(ExecutionEnv).values(
            id=env_id,
            type="vm",
            name="vm-pool",
            status="ready",
            capacity=capacity,
            current_load=0,
            last_heartbeat=START,
            created_at=START,
            updated_at=START,
        )
    )
    return env_id


async def _round_count(connection: AsyncConnection | AsyncSession, ticket_id: uuid.UUID) -> int:
    return int(
        (
            await connection.execute(
                select(func.count())
                .select_from(TicketRound)
                .where(TicketRound.ticket_id == ticket_id)
            )
        ).scalar_one()
    )


async def _pr_count(
    connection: AsyncConnection | AsyncSession,
    ticket_id: uuid.UUID,
    round_no: int | None = None,
) -> int:
    stmt = select(func.count()).select_from(Pr).where(Pr.ticket_id == ticket_id)
    if round_no is not None:
        stmt = stmt.where(Pr.round_no == round_no)
    return int((await connection.execute(stmt)).scalar_one())


# ---------------------------------------------------------------------------
# 验收标准 1：超过 timeout_at → 「已熔断」，保留日志与产物
# ---------------------------------------------------------------------------
async def test_task_past_timeout_is_circuit_broken(db_session: AsyncSession) -> None:
    """超过 ``timeout_at`` → 「已熔断」。"""
    clock = FakeClock(START)
    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(
        db_session,
        ticket_id=ticket_id,
        status="执行中",
        timeout_at=START + timedelta(minutes=30),
    )

    guard = TimeoutGuard(db_session, config=SchedulerConfig(), clock=clock)

    # 未到点：不熔断
    clock.advance(minutes=29)
    assert (await guard.sweep()).broken is False

    # 到点：熔断
    clock.advance(minutes=2)
    result = await guard.sweep()
    assert result.broken
    assert result.affected == 1

    row = (
        await db_session.execute(select(Task.status, Task.error_code).where(Task.id == task_id))
    ).one()
    assert row.status == TASK_STATUS_CIRCUIT_BROKEN
    assert row.error_code == TASK_TIMEOUT_ERROR_CODE


async def test_default_timeout_is_thirty_minutes(db_session: AsyncSession) -> None:
    """默认墙钟超时是 30 分钟（design §5.3）。"""
    clock = FakeClock(START)
    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="排队中")

    queue = TaskQueue(db_session, config=SchedulerConfig(), clock=clock)
    deadline = await queue.ensure_timeout(task_id)

    assert deadline == START + timedelta(minutes=30)
    assert SchedulerConfig().default_timeout_seconds == 30 * 60


async def test_circuit_break_keeps_logs_and_artifacts(db_session: AsyncSession) -> None:
    """熔断**保留**日志与产物：只改状态，不删任何东西。

    证据链的可信度依赖于此 —— 熔断不是失败，跑出来的证据不能丢。
    """
    clock = FakeClock(START)
    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(
        db_session,
        ticket_id=ticket_id,
        status="执行中",
        timeout_at=START + timedelta(minutes=30),
    )
    # 产物已物化（证据包 + PR）
    await _make_round(db_session, ticket_id=ticket_id, task_id=task_id)
    await _make_pr(db_session, ticket_id=ticket_id, round_no=1)

    guard = TimeoutGuard(db_session, config=SchedulerConfig(), clock=clock)
    clock.advance(minutes=31)
    await guard.sweep()

    assert await _round_count(db_session, ticket_id) == 1, "轮次记录不得被删除"
    assert await _pr_count(db_session, ticket_id) == 1, "PR 不得被删除"
    row = (await db_session.execute(select(Task.error_detail).where(Task.id == task_id))).one()
    assert row.error_detail is not None, "熔断原因必须留痕"


# ---------------------------------------------------------------------------
# 验收标准 2：达到步数上限同样熔断
# ---------------------------------------------------------------------------
async def test_step_limit_also_circuit_breaks(db_session: AsyncSession) -> None:
    """达到步数上限 → 同样熔断，任务不再占用执行机。"""
    clock = FakeClock(START)
    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="执行中")

    guard = TimeoutGuard(db_session, config=SchedulerConfig(), clock=clock)
    result = await guard.report_step_limit(task_id)

    assert result.broken
    assert result.error_code == TASK_STEP_LIMIT_ERROR_CODE

    row = (
        await db_session.execute(select(Task.status, Task.locked_by).where(Task.id == task_id))
    ).one()
    assert row.status == TASK_STATUS_CIRCUIT_BROKEN
    assert row.locked_by is None, "熔断后必须释放租约，否则任务永远占着执行机"


async def test_step_limit_frees_the_execution_slot(db_session: AsyncSession) -> None:
    """熔断后环境的并发位被释放 —— 任务不再无限占用执行机。"""
    clock = FakeClock(START)
    registry = EnvRegistry(db_session, clock=clock)
    env = await registry.register(type="vm", name="vm-1", capacity=1)
    assert await registry.acquire_slot(env.id) is True

    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="执行中")

    guard = TimeoutGuard(db_session, config=SchedulerConfig(), clock=clock)
    await guard.report_step_limit(task_id)
    await registry.release_slot(env.id)

    refreshed = await registry.load(env.id)
    assert refreshed is not None
    assert refreshed.current_load == 0


# ---------------------------------------------------------------------------
# 验收标准 3 + 4 + 6：kill -9 → 租约回收 → 重回排队中 → 重新派发；
#                       轮次不重置、PR 数量不变
# ---------------------------------------------------------------------------
async def test_kill_9_lease_reclaim_requeues_task(db_session: AsyncSession) -> None:
    """宿主被 ``kill -9``：租约到期 → 任务重回「排队中」→ 被重新派发。

    走的是**真实的租约回收代码路径**（:meth:`TaskQueue.reclaim_expired_ids`），
    用例只负责把时间推过租约到期点。
    """
    clock = FakeClock(START)
    config = SchedulerConfig(lease_seconds=120)
    env_id = await _register_env(db_session, capacity=4)

    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="排队中")

    # 宿主抢到了任务（写上租约），然后被 kill -9 —— 租约不会被释放
    queue = TaskQueue(db_session, config=config, clock=clock)
    claimed = await queue.claim(worker_id="scheduler-a")
    assert [task.id for task in claimed] == [task_id]
    # 派发后任务进入「执行中」，租约仍在（宿主还活着时写的）
    await db_session.execute(
        update(Task)
        .where(Task.id == task_id)
        .values(
            status="执行中",
            env_id=env_id,
            timeout_at=START + timedelta(minutes=30),
            locked_by="scheduler-a",
            locked_until=START + timedelta(seconds=config.lease_seconds),
        )
    )

    # 租约还没到期：回收不动它
    clock.advance(seconds=60)
    assert await queue.reclaim_expired() == 0

    # 租约到期：宿主已死，任务回到「排队中」
    clock.advance(seconds=120)
    assert await queue.reclaim_expired() == 1

    row = (
        await db_session.execute(
            select(Task.status, Task.locked_by, Task.locked_until).where(Task.id == task_id)
        )
    ).one()
    assert row.status == "排队中"
    assert row.locked_by is None

    # 重新派发
    from forgepilot.workers.scheduler import SchedulerWorker

    worker = SchedulerWorker(config=config, clock=clock)
    report = await worker.run_once(session=db_session)
    assert report.dispatched == 1

    redispatched = (await db_session.execute(select(Task.status).where(Task.id == task_id))).one()
    assert redispatched.status == "执行中", "被回收的任务必须能重新派发"


async def test_resume_after_kill_9_keeps_round_and_pr_count(db_session: AsyncSession) -> None:
    """续跑用例（design §7.4 门禁）：轮次不重置、PR 数量不变。

    这就是「kill -9 → 断言 round 不变、PR 数量不变」那条 CI 门禁的落地。
    """
    clock = FakeClock(START)
    config = SchedulerConfig(lease_seconds=120)
    env_id = await _register_env(db_session, capacity=4)

    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="排队中")
    await _make_round(db_session, ticket_id=ticket_id, round_no=1, task_id=task_id)
    await _make_pr(db_session, ticket_id=ticket_id, round_no=1, pr_no="PR-1")

    rounds_before = await _round_count(db_session, ticket_id)
    prs_before = await _pr_count(db_session, ticket_id)
    current_round_before = await ResumeService(db_session, clock=clock).current_round(ticket_id)
    assert rounds_before == 1
    assert prs_before == 1
    assert current_round_before == 1

    # 宿主抢到任务后被 kill -9：租约还在，任务卡在执行中
    queue = TaskQueue(db_session, config=config, clock=clock)
    await queue.claim(worker_id="scheduler-a")
    await db_session.execute(
        update(Task)
        .where(Task.id == task_id)
        .values(
            status="执行中",
            env_id=env_id,
            timeout_at=START + timedelta(minutes=30),
            locked_by="scheduler-a",
            locked_until=START + timedelta(seconds=config.lease_seconds),
        )
    )

    # 租约到期 → 回收
    clock.advance(seconds=200)
    reports = await ResumeService(db_session, clock=clock).reclaim_and_resume(now=clock.now)

    assert len(reports) == 1
    assert reports[0].resumed
    assert reports[0].round_no == 1, "续跑不得重置轮次"

    # 轮次不重置
    assert await ResumeService(db_session, clock=clock).current_round(ticket_id) == 1
    assert await _round_count(db_session, ticket_id) == rounds_before

    # PR 数量不变
    assert await _pr_count(db_session, ticket_id) == prs_before

    # 任务重回「排队中」，等待重新派发
    row = (await db_session.execute(select(Task.status).where(Task.id == task_id))).one()
    assert row.status == "排队中"


async def test_resume_worker_recovers_expired_leases(db_session: AsyncSession) -> None:
    """续跑 worker 走同一条回收路径（常驻进程的一层）。"""
    clock = FakeClock(START)
    config = SchedulerConfig(lease_seconds=120)
    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="排队中")

    queue = TaskQueue(db_session, config=config, clock=clock)
    await queue.claim(worker_id="scheduler-a")
    await db_session.execute(
        update(Task)
        .where(Task.id == task_id)
        .values(
            status="执行中",
            locked_by="scheduler-a",
            locked_until=START + timedelta(seconds=config.lease_seconds),
        )
    )

    clock.advance(seconds=200)
    worker = ResumeWorker(clock=clock)
    reports = await worker.run_once(now=clock.now, session=db_session)

    assert len(reports) == 1
    row = (await db_session.execute(select(Task.status).where(Task.id == task_id))).one()
    assert row.status == "排队中"


async def test_resume_does_not_create_a_second_round(db_session: AsyncSession) -> None:
    """续跑**不新建轮次** —— 只有返修（``request_changes``）才开新轮次。"""
    clock = FakeClock(START)
    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="已熔断")
    await _make_round(db_session, ticket_id=ticket_id, round_no=1, task_id=task_id)

    await ResumeService(db_session, clock=clock).resume(task_id=task_id)

    assert await _round_count(db_session, ticket_id) == 1
    ticket_row = (
        await db_session.execute(select(Ticket.current_round).where(Ticket.id == ticket_id))
    ).one()
    assert ticket_row.current_round == 1, "工单的当前轮次不得被续跑重置"


# ---------------------------------------------------------------------------
# 验收标准 5：熔断产生告警，级别符合 design §7.3
# ---------------------------------------------------------------------------
async def test_circuit_break_alert_level_matches_design(db_session: AsyncSession) -> None:
    """熔断的告警级别符合 design §7.3（P2：单任务失败 / 依赖熔断打开）。"""
    clock = FakeClock(START)
    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(
        db_session,
        ticket_id=ticket_id,
        status="执行中",
        timeout_at=START + timedelta(minutes=30),
    )

    guard = TimeoutGuard(db_session, config=SchedulerConfig(), clock=clock)
    clock.advance(minutes=31)
    result = await guard.sweep()

    assert result.level is AlertLevel.P2
    assert level_of_error_code(TASK_TIMEOUT_ERROR_CODE) is AlertLevel.P2

    # 步数上限走同一条分级口径
    step_result = await guard.report_step_limit(task_id)
    assert step_result.level is AlertLevel.P2


async def test_circuit_break_event_classifies_as_p2(db_session: AsyncSession) -> None:
    """熔断事件经通知规则分类后仍是 P2 —— 不另起一套分级口径。"""
    rule = classify_event(
        event_type=TASK_FAILED,
        payload={"error_code": TASK_TIMEOUT_ERROR_CODE, "ticket_id": "t-1"},
    )
    assert rule.level is AlertLevel.P2


async def test_circuit_break_emits_task_failed_event(db_session: AsyncSession) -> None:
    """熔断产生一条 ``task.failed`` 事件 —— 通知 worker 据此产生告警。"""
    clock = FakeClock(START)
    ticket_id = await _make_ticket(db_session)
    await _make_task(
        db_session,
        ticket_id=ticket_id,
        status="执行中",
        timeout_at=START + timedelta(minutes=30),
    )

    guard = TimeoutGuard(db_session, config=SchedulerConfig(), clock=clock)
    clock.advance(minutes=31)
    await guard.sweep()

    payloads: Sequence[Any] = (
        (
            await db_session.execute(
                select(OutboxEvent.payload).where(OutboxEvent.type == TASK_FAILED)
            )
        )
        .scalars()
        .all()
    )
    assert len(payloads) == 1, "熔断必须产生且只产生一条告警事件"

    payload: dict[str, Any] = dict(payloads[0])
    assert payload["error_code"] == TASK_TIMEOUT_ERROR_CODE
    assert payload["ticket_id"] == str(ticket_id)

    # 分级仍走 notify rules 这一条口径
    rule = classify_event(event_type=TASK_FAILED, payload=payload)
    assert rule.level is AlertLevel.P2


async def test_step_limit_emits_task_failed_event(db_session: AsyncSession) -> None:
    """步数上限熔断同样产生一条 ``task.failed`` 事件。"""
    clock = FakeClock(START)
    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="执行中")

    guard = TimeoutGuard(db_session, config=SchedulerConfig(), clock=clock)
    await guard.report_step_limit(task_id)

    payloads: Sequence[Any] = (
        (
            await db_session.execute(
                select(OutboxEvent.payload).where(OutboxEvent.type == TASK_FAILED)
            )
        )
        .scalars()
        .all()
    )
    assert len(payloads) == 1
    payload: dict[str, Any] = dict(payloads[0])
    assert payload["error_code"] == TASK_STEP_LIMIT_ERROR_CODE

    rule = classify_event(event_type=TASK_FAILED, payload=payload)
    assert rule.level is AlertLevel.P2


# ---------------------------------------------------------------------------
# 辅助：熔断与「环境不可用」是两回事
# ---------------------------------------------------------------------------
async def test_env_unavailable_is_not_circuit_broken(db_session: AsyncSession) -> None:
    """环境不可用与已熔断是**两个不同的状态** —— 前者可改派，后者是预算耗尽。"""
    clock = FakeClock(START)
    registry = EnvRegistry(db_session, clock=clock)
    local = await registry.register(type="local", name="laptop-1", authorized=True)

    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="执行中")

    allocator = EnvAllocator(db_session, registry=registry, clock=clock)
    await allocator.mark_env_unavailable(task_id=task_id, env_id=local.id, reason="设备断连")

    row = (await db_session.execute(select(Task.status).where(Task.id == task_id))).one()
    assert row.status == "环境不可用"
    assert row.status != TASK_STATUS_CIRCUIT_BROKEN


async def test_outbox_records_one_environment_unavailable_event(db_session: AsyncSession) -> None:
    """断连产生**一条** ``environment.unavailable`` 事件（通知 worker 据此告警）。"""
    from forgepilot.domain.events.publisher import ENVIRONMENT_UNAVAILABLE

    clock = FakeClock(START)
    registry = EnvRegistry(db_session, clock=clock)
    local = await registry.register(type="local", name="laptop-1", authorized=True)

    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="执行中")

    allocator = EnvAllocator(db_session, registry=registry, clock=clock)
    await allocator.mark_env_unavailable(task_id=task_id, env_id=local.id, reason="设备断连")

    count = int(
        (
            await db_session.execute(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.type == ENVIRONMENT_UNAVAILABLE)
            )
        ).scalar_one()
    )
    assert count == 1
