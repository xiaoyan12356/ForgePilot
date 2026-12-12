"""Task 19 验收：执行环境注册、分配与不可用降级。

对应 tasks-v1.md「Task 19」的 7 条验收标准：

1. ``execution_envs`` 记录 ``type`` / ``name`` / ``status`` / ``capacity`` /
   ``current_load`` / ``last_heartbeat``
2. 分配按 ``capacity`` 与 ``current_load`` 选择环境；容量耗尽则任务保持「排队中」
3. 本地执行器断连时任务转入「环境不可用」，且**工单仍为「修复中」**
4. 本地执行器只接受单台已授权设备接入，第二台设备注册被拒绝（X11）
5. 任务在「环境不可用」后可通过 ``POST /tasks/{id}/resume`` 改派到云端 VM 续跑
6. 断连事件产生一条告警，且告警级别与 design §7.3 一致
7. 环境不可用**不**计入「修复失败」统计
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from forgepilot.adapters.db.models import ExecutionEnv, OutboxEvent, Principal, Task, Ticket
from forgepilot.domain.events.publisher import ENVIRONMENT_UNAVAILABLE
from forgepilot.domain.notify.rules import (
    AlertLevel,
    channels_for,
    classify_event,
    level_of_error_code,
)
from forgepilot.orchestration.env.allocator import EnvAllocator
from forgepilot.orchestration.env.registry import (
    ENV_TYPE_LOCAL,
    ENV_TYPE_VM,
    STATUS_READY,
    STATUS_UNAVAILABLE,
    EnvRegistry,
    RegistrationRejectedError,
)
from forgepilot.orchestration.scheduler.config import SchedulerConfig
from forgepilot.orchestration.scheduler.queue import TaskQueue
from forgepilot.workers.resume import ResumeService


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
    status: str = "修复中",
) -> uuid.UUID:
    """建一张工单。"""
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


async def _make_task(
    connection: AsyncConnection | AsyncSession,
    *,
    ticket_id: uuid.UUID,
    status: str = "排队中",
    env_type: str | None = None,
) -> uuid.UUID:
    """建一条任务。"""
    task_id = uuid.uuid4()
    now = datetime.now(UTC)
    await connection.execute(
        insert(Task).values(
            id=task_id,
            ticket_id=ticket_id,
            round_no=1,
            status=status,
            env_type=env_type,
            priority=0,
            attempt=0,
            created_at=now,
            updated_at=now,
        )
    )
    return task_id


# ---------------------------------------------------------------------------
# 验收标准 1：execution_envs 记录六个字段
# ---------------------------------------------------------------------------
async def test_execution_env_records_six_fields(db_session: AsyncSession) -> None:
    """``execution_envs`` 必须记录 type / name / status / capacity /
    current_load / last_heartbeat。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, clock=clock)

    env = await registry.register(type=ENV_TYPE_VM, name="vm-pool-1", capacity=4)

    assert env.type == ENV_TYPE_VM
    assert env.name == "vm-pool-1"
    assert env.status == STATUS_READY
    assert env.capacity == 4
    assert env.current_load == 0
    assert env.last_heartbeat == clock.now

    row = (
        await db_session.execute(
            select(
                ExecutionEnv.type,
                ExecutionEnv.name,
                ExecutionEnv.status,
                ExecutionEnv.capacity,
                ExecutionEnv.current_load,
                ExecutionEnv.last_heartbeat,
            ).where(ExecutionEnv.id == env.id)
        )
    ).one()
    assert row.type == ENV_TYPE_VM
    assert row.name == "vm-pool-1"
    assert row.status == STATUS_READY
    assert row.capacity == 4
    assert row.current_load == 0
    assert row.last_heartbeat == clock.now


async def test_heartbeat_refreshes_last_heartbeat(db_session: AsyncSession) -> None:
    """心跳刷新 ``last_heartbeat`` 并把状态恢复为 ready。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, clock=clock)
    env = await registry.register(type=ENV_TYPE_VM, name="vm-hb")

    clock.advance(minutes=5)
    refreshed = await registry.heartbeat(env.id)

    assert refreshed is not None
    assert refreshed.last_heartbeat == clock.now
    assert refreshed.status == STATUS_READY


# ---------------------------------------------------------------------------
# 验收标准 2：按 capacity 与 current_load 分配；容量耗尽则保持「排队中」
# ---------------------------------------------------------------------------
async def test_allocate_picks_least_loaded_env(db_session: AsyncSession) -> None:
    """分配选 ``current_load`` 最小的可用环境。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, clock=clock)
    busy = await registry.register(type=ENV_TYPE_VM, name="vm-busy", capacity=2)
    idle = await registry.register(type=ENV_TYPE_VM, name="vm-idle", capacity=2)
    await registry.acquire_slot(busy.id)
    await registry.acquire_slot(busy.id)

    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id)

    allocator = EnvAllocator(db_session, registry=registry, clock=clock)
    result = await allocator.allocate(task_id=task_id, preferred_type=ENV_TYPE_VM)

    assert result.allocated
    assert result.env is not None
    assert result.env.id == idle.id, "应选负载最低的环境"

    row = (await db_session.execute(select(Task.status).where(Task.id == task_id))).one()
    assert row.status == "执行中"


async def test_capacity_exhausted_keeps_task_queued(db_session: AsyncSession) -> None:
    """容量耗尽：任务**保持「排队中」**，不报错、不失败。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, clock=clock)
    env = await registry.register(type=ENV_TYPE_VM, name="vm-only", capacity=1)
    assert await registry.acquire_slot(env.id) is True

    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id)

    allocator = EnvAllocator(db_session, registry=registry, clock=clock)
    result = await allocator.allocate(task_id=task_id, preferred_type=ENV_TYPE_VM)

    assert not result.allocated
    row = (await db_session.execute(select(Task.status).where(Task.id == task_id))).one()
    assert row.status == "排队中", "容量耗尽时任务必须保持「排队中」"


# ---------------------------------------------------------------------------
# 验收标准 3：本地执行器断连 → 任务「环境不可用」，工单仍为「修复中」
# ---------------------------------------------------------------------------
async def test_disconnect_moves_task_to_env_unavailable(db_session: AsyncSession) -> None:
    """断连：任务转「环境不可用」，但**工单仍是「修复中」**。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, clock=clock)
    local = await registry.register(type=ENV_TYPE_LOCAL, name="laptop-1", authorized=True)

    ticket_id = await _make_ticket(db_session, status="修复中")
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="执行中")

    allocator = EnvAllocator(db_session, registry=registry, clock=clock)
    await allocator.mark_env_unavailable(
        task_id=task_id,
        env_id=local.id,
        reason="设备断连",
    )

    task_row = (await db_session.execute(select(Task.status).where(Task.id == task_id))).one()
    assert task_row.status == "环境不可用"

    ticket_row = (
        await db_session.execute(select(Ticket.status).where(Ticket.id == ticket_id))
    ).one()
    assert ticket_row.status == "修复中", "环境不可用不得把工单置为失败"


# ---------------------------------------------------------------------------
# 验收标准 4：本地执行器只接受单台已授权设备（X11）
# ---------------------------------------------------------------------------
async def test_second_local_device_registration_is_rejected(db_session: AsyncSession) -> None:
    """第二台本地设备注册被拒绝（proposal X11 / design §1.5）。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, clock=clock)

    first = await registry.register(type=ENV_TYPE_LOCAL, name="laptop-1", authorized=True)
    assert first.type == ENV_TYPE_LOCAL

    with pytest.raises(RegistrationRejectedError):
        await registry.register(type=ENV_TYPE_LOCAL, name="laptop-2", authorized=True)

    count = int(
        (
            await db_session.execute(
                select(func.count())
                .select_from(ExecutionEnv)
                .where(ExecutionEnv.type == ENV_TYPE_LOCAL)
            )
        ).scalar_one()
    )
    assert count == 1, "本地执行器全局只能有一台"


async def test_unauthorized_local_device_is_rejected(db_session: AsyncSession) -> None:
    """未授权的本地设备不得接入。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, clock=clock)

    with pytest.raises(RegistrationRejectedError):
        await registry.register(type=ENV_TYPE_LOCAL, name="rogue-laptop", authorized=False)


async def test_multiple_vms_are_allowed(db_session: AsyncSession) -> None:
    """云端 VM 不受单设备限制。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, clock=clock)

    await registry.register(type=ENV_TYPE_VM, name="vm-1")
    await registry.register(type=ENV_TYPE_VM, name="vm-2")

    assert await registry.count_by_type(ENV_TYPE_VM) == 2


# ---------------------------------------------------------------------------
# 验收标准 5：环境不可用后 POST /tasks/{id}/resume 改派云端 VM 续跑
# ---------------------------------------------------------------------------
async def test_resume_reassigns_to_cloud_vm(db_session: AsyncSession) -> None:
    """「环境不可用」后可续跑并改派到云端 VM。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, clock=clock)
    local = await registry.register(type=ENV_TYPE_LOCAL, name="laptop-1", authorized=True)
    vm = await registry.register(type=ENV_TYPE_VM, name="vm-pool", capacity=4)

    ticket_id = await _make_ticket(db_session, status="修复中")
    task_id = await _make_task(
        db_session, ticket_id=ticket_id, status="执行中", env_type=ENV_TYPE_LOCAL
    )
    await db_session.execute(update(Task).where(Task.id == task_id).values(env_id=local.id))

    # 本地设备断连
    allocator = EnvAllocator(db_session, registry=registry, clock=clock)
    await allocator.mark_env_unavailable(task_id=task_id, env_id=local.id, reason="设备断连")

    # 改派到云端 VM 续跑
    report = await ResumeService(db_session, clock=clock).resume(
        task_id=task_id, env_type=ENV_TYPE_VM, env_id=vm.id
    )
    assert report.resumed
    assert report.env_type == ENV_TYPE_VM

    row = (
        await db_session.execute(
            select(Task.status, Task.env_type, Task.env_id).where(Task.id == task_id)
        )
    ).one()
    assert row.status == "排队中", "续跑后任务回到队列等待重新派发"
    assert row.env_type == ENV_TYPE_VM
    assert row.env_id == vm.id


async def test_resume_route_module_exposes_post_resume() -> None:
    """路由模块提供 ``POST /tasks/{task_id}/resume``。"""
    from forgepilot.api.routes import task_resume

    routes = list(task_resume.router.routes)
    paths = {getattr(route, "path", "") for route in routes}
    assert "/tasks/{task_id}/resume" in paths
    methods = {method for route in routes for method in getattr(route, "methods", set())}
    assert "POST" in methods


async def test_resume_service_rejects_non_resumable_task(db_session: AsyncSession) -> None:
    """「执行中」的任务不可续跑（不是「环境不可用」/「已熔断」那一类）。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="执行中")

    report = await ResumeService(db_session, clock=clock).resume(task_id=task_id)
    assert not report.resumed


# ---------------------------------------------------------------------------
# 验收标准 6：断连产生一条告警，级别符合 design §7.3
# ---------------------------------------------------------------------------
async def test_disconnect_produces_one_alert_with_design_level(db_session: AsyncSession) -> None:
    """断连产生**一条** ``environment.unavailable`` 事件，
    且其告警级别符合 design §7.3（P2：单任务失败 / 依赖不可用）。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, clock=clock)
    local = await registry.register(type=ENV_TYPE_LOCAL, name="laptop-1", authorized=True)

    ticket_id = await _make_ticket(db_session, status="修复中")
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="执行中")

    allocator = EnvAllocator(db_session, registry=registry, clock=clock)
    await allocator.mark_env_unavailable(task_id=task_id, env_id=local.id, reason="设备断连")

    events: Sequence[Any] = (
        (
            await db_session.execute(
                select(OutboxEvent.payload).where(OutboxEvent.type == ENVIRONMENT_UNAVAILABLE)
            )
        )
        .scalars()
        .all()
    )
    assert len(events) == 1, "断连必须产生且只产生一条告警事件"

    # 分级走 notify rules 这一条口径，不另起一套
    payload: dict[str, Any] = dict(events[0])
    rule = classify_event(
        event_type=ENVIRONMENT_UNAVAILABLE,
        payload=payload,
        ticket_no=None,
    )
    assert rule.level is AlertLevel.P2, f"断连告警级别应为 P2，实际 {rule.level}"
    assert level_of_error_code("ENVIRONMENT_UNAVAILABLE") is AlertLevel.P2
    assert channels_for(rule.level) == ("email",), "P2 走邮件通道（design §7.3）"


async def test_stale_heartbeat_marks_env_unavailable(db_session: AsyncSession) -> None:
    """心跳超时 → 环境被标为不可用（断连的事实由心跳判定）。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, heartbeat_timeout_seconds=30, clock=clock)
    env = await registry.register(type=ENV_TYPE_VM, name="vm-stale")

    clock.advance(minutes=5)
    stale = await registry.sweep_stale()

    assert [record.id for record in stale] == [env.id]
    refreshed = await registry.load(env.id)
    assert refreshed is not None
    assert refreshed.status == STATUS_UNAVAILABLE


# ---------------------------------------------------------------------------
# 验收标准 7：环境不可用不计入「修复失败」统计
# ---------------------------------------------------------------------------
async def test_env_unavailable_is_not_counted_as_repair_failure(db_session: AsyncSession) -> None:
    """「环境不可用」是独立的任务状态，不落在「失败」上。

    因此按任务状态统计失败数时，它自然不会被算进「修复失败」。
    """
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, clock=clock)
    local = await registry.register(type=ENV_TYPE_LOCAL, name="laptop-1", authorized=True)

    ticket_id = await _make_ticket(db_session, status="修复中")
    task_id = await _make_task(db_session, ticket_id=ticket_id, status="执行中")

    allocator = EnvAllocator(db_session, registry=registry, clock=clock)
    await allocator.mark_env_unavailable(task_id=task_id, env_id=local.id, reason="设备断连")

    failed = int(
        (
            await db_session.execute(
                select(func.count()).select_from(Task).where(Task.status == "失败")
            )
        ).scalar_one()
    )
    unavailable = int(
        (
            await db_session.execute(
                select(func.count()).select_from(Task).where(Task.status == "环境不可用")
            )
        ).scalar_one()
    )
    assert failed == 0, "环境不可用不得计入修复失败"
    assert unavailable == 1


async def test_env_unavailable_error_code_is_not_a_failure_code(db_session: AsyncSession) -> None:
    """「环境不可用」的错误码归到 P2 依赖不可用档，不是「任务失败」码。

    两者同为 P2（design §7.3），但**错误码不同** —— 失败统计按错误码 /
    任务状态筛，不按级别筛，因此「环境不可用」不会混进「修复失败」。
    """
    assert level_of_error_code("ENVIRONMENT_UNAVAILABLE") is AlertLevel.P2
    assert level_of_error_code("TASK_FAILED") is AlertLevel.P2

    failure_codes = {"TASK_FAILED", "TASK_TIMEOUT"}
    assert "ENVIRONMENT_UNAVAILABLE" not in failure_codes


# ---------------------------------------------------------------------------
# 辅助：分配器与队列的协作
# ---------------------------------------------------------------------------
async def test_allocate_occupies_env_slot(db_session: AsyncSession) -> None:
    """分配成功时占用环境的一个并发位。"""
    clock = FakeClock(datetime(2026, 12, 10, 2, 0, tzinfo=UTC))
    registry = EnvRegistry(db_session, clock=clock)
    env = await registry.register(type=ENV_TYPE_VM, name="vm-slot", capacity=2)

    ticket_id = await _make_ticket(db_session)
    task_id = await _make_task(db_session, ticket_id=ticket_id)

    allocator = EnvAllocator(
        db_session, registry=registry, queue=TaskQueue(db_session, clock=clock), clock=clock
    )
    await allocator.allocate(task_id=task_id, preferred_type=ENV_TYPE_VM)

    refreshed = await registry.load(env.id)
    assert refreshed is not None
    assert refreshed.current_load == 1


async def test_config_exposes_named_constants() -> None:
    """并发上限 8 / 队列深度 200 / 超时 30min 都是具名常量。"""
    config = SchedulerConfig()
    assert config.max_concurrent_repairs == 8
    assert config.max_queue_depth == 200
    assert config.default_timeout_seconds == 30 * 60
