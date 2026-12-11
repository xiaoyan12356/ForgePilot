"""Task 11 验收：outbox 投递 worker 与消费端幂等去重。

对应 tasks-v1.md「Task 11」的 6 条验收标准：

1. 投递 worker 使用 ``FOR UPDATE SKIP LOCKED`` 批量抢占，多个投递者互不阻塞
2. 同一 ``event_id`` 被投递 2 次时，消费端只产生 1 次副作用
3. 投递延迟 P95 < 10s
4. 投递进程在标记 ``published_at`` 前被 kill 后，未标记事件在重启后被重新投递
5. 消费者连续失败 3 次后进入重试上限并产生告警，事件不被静默丢弃
6. 消费端去重记录保留 7 天

另附三条链路用例：初筛结论 → 工单状态流转（design §2.3.1 的事件通道）。

**每个用例用自己独有的事件类型与消费者名** —— 投递器只抢自己订阅的类型，
用例之间因此互不干扰。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import OutboxEvent, Principal, ProcessedEvent, Ticket
from forgepilot.common.event_bus import Event, EventBus
from forgepilot.domain.tickets.consumers import (
    CONSUMER_NAME as M2_CONSUMER,
)
from forgepilot.domain.tickets.consumers import (
    handle_ticket_triaged,
)
from forgepilot.domain.tickets.transitions import NEED_INFO, READY, STATE_GRAPH
from forgepilot.orchestration.triage.consumer import CONSUMER_NAME as M3_CONSUMER
from forgepilot.orchestration.triage.consumer import TriageConsumer
from forgepilot.workers.outbox_dispatcher import OutboxDispatcher, Subscription

SRC = Path(__file__).resolve().parents[2] / "src"

TICKET_SYNCED = "ticket.synced"
TICKET_TRIAGED = "ticket.triaged"


class RecordingHandler:
    """记录调用次数的处理函数。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[uuid.UUID] = []
        self._fail = fail

    async def __call__(self, event: Event, session: AsyncSession) -> None:
        self.calls.append(event.event_id)
        if self._fail:
            raise RuntimeError("消费失败（测试用）")


async def _make_ticket(
    connection: AsyncConnection | AsyncSession,
    *,
    status: str = "分析中",
    triage_state: str = "pending",
) -> uuid.UUID:
    principal_id = uuid.uuid4()
    ticket_id = uuid.uuid4()
    await connection.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试",
            groups=[],
            active=True,
        )
    )
    await connection.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="重试偶发失败",
            module="交易",
            status=status,
            owner_principal_id=principal_id,
            triage_state=triage_state,
            triage_gaps=[],
            current_round=0,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            version=1,
        )
    )
    return ticket_id


async def _emit(
    connection: AsyncConnection | AsyncSession,
    *,
    event_type: str,
    aggregate_id: str,
    payload: dict[str, Any] | None = None,
    event_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """往 outbox 里写一条事件。"""
    eid = event_id or uuid.uuid4()
    await connection.execute(
        insert(OutboxEvent).values(
            event_id=eid,
            type=event_type,
            version=1,
            aggregate_type="ticket",
            aggregate_id=aggregate_id,
            payload=payload or {},
            created_at=datetime.now(UTC),
            attempts=0,
        )
    )
    return eid


def _dispatcher(
    factory: async_sessionmaker[AsyncSession],
    handler: Any,
    *,
    consumer: str,
    event_types: tuple[str, ...],
    max_attempts: int = 3,
    alert: Any = None,
) -> OutboxDispatcher:
    return OutboxDispatcher(
        factory,
        subscriptions=[Subscription(name=consumer, event_types=event_types, handler=handler)],
        max_attempts=max_attempts,
        alert=alert,
    )


# ---------------------------------------------------------------------------
# 验收标准 1：FOR UPDATE SKIP LOCKED 批量抢占，多个投递者互不阻塞
# ---------------------------------------------------------------------------
def test_claim_uses_for_update_skip_locked() -> None:
    """抢占必须带 SKIP LOCKED —— 否则多个投递者会互相等锁。"""
    source = (SRC / "forgepilot" / "workers" / "outbox_dispatcher.py").read_text(encoding="utf-8")
    assert "with_for_update(skip_locked=True)" in source


async def test_two_dispatchers_do_not_block_each_other(db_engine: AsyncEngine) -> None:
    """两个投递者并发抢同一批事件：各拿各的，每条事件只被处理一次。

    用两个独立连接（真实并发）而不是同一个连接上的两个会话 —— 同一连接
    无法并发执行语句，测不出 SKIP LOCKED 的效果。
    """
    event_type = "test.concurrent.synced"
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    handler_a = RecordingHandler()
    handler_b = RecordingHandler()

    async with factory() as session, session.begin():
        for index in range(20):
            await _emit(
                session,
                event_type=event_type,
                aggregate_id=f"FP-{index}",
                payload={"ticket_id": f"FP-{index}"},
            )

    dispatcher_a = _dispatcher(
        factory, handler_a, consumer="test.concurrent.a", event_types=(event_type,)
    )
    dispatcher_b = _dispatcher(
        factory, handler_b, consumer="test.concurrent.b", event_types=(event_type,)
    )

    await asyncio.gather(dispatcher_a.dispatch_once(), dispatcher_b.dispatch_once())

    delivered = len(handler_a.calls) + len(handler_b.calls)
    assert delivered == 20, "每条事件都应恰好被一个投递者处理"
    assert not set(handler_a.calls) & set(handler_b.calls), "同一条事件不得被处理两次"

    async with factory() as session, session.begin():
        await session.execute(delete(OutboxEvent).where(OutboxEvent.type == event_type))


async def test_batch_claim_picks_up_all_pending_events(db_connection: AsyncConnection) -> None:
    """批量抢占：一轮把待投递事件全部取走。"""
    event_type = "test.batch.synced"
    factory = async_sessionmaker(bind=db_connection)
    handler = RecordingHandler()
    dispatcher = _dispatcher(factory, handler, consumer="test.batch", event_types=(event_type,))

    for index in range(5):
        await _emit(
            db_connection,
            event_type=event_type,
            aggregate_id=f"FP-{index}",
            payload={},
        )

    report = await dispatcher.dispatch_once()
    assert report.claimed == 5
    assert report.delivered == 5
    assert len(handler.calls) == 5


async def test_unsubscribed_event_types_are_not_claimed(
    db_connection: AsyncConnection,
) -> None:
    """没人订阅的事件类型不抢占 —— 否则将来补上消费者时事件已经没了。"""
    factory = async_sessionmaker(bind=db_connection)
    handler = RecordingHandler()
    dispatcher = _dispatcher(
        factory, handler, consumer="test.subscribed", event_types=("test.subscribed.only",)
    )

    await _emit(
        db_connection,
        event_type="test.subscribed.other",
        aggregate_id="FP-1",
        payload={},
    )

    report = await dispatcher.dispatch_once()
    assert report.claimed == 0
    assert handler.calls == []


# ---------------------------------------------------------------------------
# 验收标准 2：同一 event_id 投递两次，消费端只产生一次副作用
# ---------------------------------------------------------------------------
async def test_duplicate_delivery_produces_one_side_effect(
    db_connection: AsyncConnection,
) -> None:
    event_type = "test.duplicate.synced"
    factory = async_sessionmaker(bind=db_connection)
    handler = RecordingHandler()
    dispatcher = _dispatcher(factory, handler, consumer="test.duplicate", event_types=(event_type,))

    event_id = await _emit(
        db_connection,
        event_type=event_type,
        aggregate_id="FP-1",
        payload={},
    )

    first = await dispatcher.dispatch_once()
    assert first.delivered == 1
    assert len(handler.calls) == 1

    # 模拟重复投递：把 published_at 清掉，同一个 event_id 再来一次
    await db_connection.execute(
        update(OutboxEvent).where(OutboxEvent.event_id == event_id).values(published_at=None)
    )

    second = await dispatcher.dispatch_once()
    assert second.duplicates == 1
    assert second.delivered == 0
    assert len(handler.calls) == 1, "同一事件不得产生第二次副作用"


async def test_different_consumers_each_handle_the_event_once(
    db_connection: AsyncConnection,
) -> None:
    """去重键含消费者：同一个事件可以被两个消费者各处理一次。

    若去重键只是 event_id，第二个消费者会被误判成「重复」而永远收不到事件。
    """
    event_type = "test.multi.synced"
    factory = async_sessionmaker(bind=db_connection)
    handler_a = RecordingHandler()
    handler_b = RecordingHandler()
    await _emit(db_connection, event_type=event_type, aggregate_id="FP-1", payload={})

    dispatcher = OutboxDispatcher(
        factory,
        subscriptions=[
            Subscription(name="test.multi.a", event_types=(event_type,), handler=handler_a),
            Subscription(name="test.multi.b", event_types=(event_type,), handler=handler_b),
        ],
    )
    report = await dispatcher.dispatch_once()

    assert report.delivered == 2
    assert len(handler_a.calls) == 1
    assert len(handler_b.calls) == 1


# ---------------------------------------------------------------------------
# 验收标准 3：投递延迟 P95 < 10s
# ---------------------------------------------------------------------------
async def test_dispatch_latency_p95_within_budget(db_connection: AsyncConnection) -> None:
    """事件从写入到投递完成的延迟，P95 必须小于 10 秒。"""
    event_type = "test.latency.synced"
    factory = async_sessionmaker(bind=db_connection)
    handler = RecordingHandler()
    dispatcher = _dispatcher(factory, handler, consumer="test.latency", event_types=(event_type,))

    for index in range(20):
        await _emit(
            db_connection,
            event_type=event_type,
            aggregate_id=f"FP-{index}",
            payload={},
        )

    report = await dispatcher.dispatch_once()
    assert len(report.latencies) == 20
    latencies = sorted(report.latencies)
    p95 = latencies[int(len(latencies) * 0.95) - 1]
    assert p95 < 10.0, f"投递延迟 P95 {p95:.3f}s 超过 10s 预算"


# ---------------------------------------------------------------------------
# 验收标准 4：标记 published_at 前被 kill → 重启后重新投递
# ---------------------------------------------------------------------------
class PublishingHandler:
    """处理函数：往 outbox 写一条派生事件。

    副作用落在**数据库**里，才能验证事务回滚真的把它撤销了 ——
    Python 侧的调用计数回滚不了。
    """

    def __init__(self, derived_type: str) -> None:
        self.derived_type = derived_type
        self.calls = 0

    async def __call__(self, event: Event, session: AsyncSession) -> None:
        self.calls += 1
        await session.execute(
            insert(OutboxEvent).values(
                event_id=uuid.uuid4(),
                type=self.derived_type,
                version=1,
                aggregate_type="ticket",
                aggregate_id=event.aggregate_id,
                payload={},
                created_at=datetime.now(UTC),
                attempts=0,
            )
        )


async def test_unpublished_event_is_redelivered_after_restart(db_engine: AsyncEngine) -> None:
    """投递进程在标记前被 kill：整笔回滚，重启后事件重新投递且只产生一次副作用。

    用**独立连接**而不是测试夹具的事务连接 —— 这里要的是真实的事务回滚，
    而不是保存点。
    """
    event_type = "test.kill.synced"
    derived_type = "test.kill.derived"
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    handler = PublishingHandler(derived_type)
    dispatcher = _dispatcher(factory, handler, consumer="test.kill", event_types=(event_type,))

    async with factory() as session, session.begin():
        event_id = await _emit(session, event_type=event_type, aggregate_id="FP-1", payload={})

    # 第一次：处理完就「被 kill」——事务回滚，published_at 没被标记
    async with factory() as session:
        await dispatcher.dispatch_once(session=session)
        await session.rollback()  # 模拟进程在提交前被 kill

    async with factory() as session:
        row = (
            await session.execute(
                select(OutboxEvent.published_at, OutboxEvent.attempts).where(
                    OutboxEvent.event_id == event_id
                )
            )
        ).one()
        assert row.published_at is None, "被 kill 的事件不得标记为已投递"
        assert row.attempts == 0
        derived = (
            await session.execute(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.type == derived_type)
            )
        ).scalar_one()
        assert derived == 0, "回滚后副作用一并撤销"

        # 重启：事件被重新投递
        report = await dispatcher.dispatch_once()
        assert report.delivered == 1
        derived = (
            await session.execute(
                select(func.count())
                .select_from(OutboxEvent)
                .where(OutboxEvent.type == derived_type)
            )
        ).scalar_one()
        assert derived == 1, "重启后副作用只发生一次"

        published = (
            await session.execute(
                select(OutboxEvent.published_at).where(OutboxEvent.event_id == event_id)
            )
        ).one()
        assert published.published_at is not None

    async with factory() as session, session.begin():
        await session.execute(
            delete(OutboxEvent).where(OutboxEvent.type.in_([event_type, derived_type]))
        )
        await session.execute(delete(ProcessedEvent).where(ProcessedEvent.consumer == "test.kill"))


# ---------------------------------------------------------------------------
# 验收标准 5：连续失败 3 次 → 重试上限 + 告警，事件不被静默丢弃
# ---------------------------------------------------------------------------
async def test_retry_limit_raises_alert_and_keeps_event(
    db_connection: AsyncConnection,
) -> None:
    event_type = "test.retry.synced"
    factory = async_sessionmaker(bind=db_connection)
    handler = RecordingHandler(fail=True)
    alerts: list[tuple[uuid.UUID, int, BaseException]] = []
    dispatcher = _dispatcher(
        factory,
        handler,
        consumer="test.retry",
        event_types=(event_type,),
        max_attempts=3,
        alert=lambda event, attempts, exc: alerts.append((event.event_id, attempts, exc)),
    )

    event_id = await _emit(
        db_connection,
        event_type=event_type,
        aggregate_id="FP-1",
        payload={},
    )

    for expected_attempts in (1, 2, 3):
        report = await dispatcher.dispatch_once()
        assert report.failed == 1
        assert report.dead_lettered == (1 if expected_attempts == 3 else 0)

    assert len(alerts) == 1, "达到重试上限时必须产生告警"
    assert alerts[0][0] == event_id
    assert alerts[0][1] == 3

    row = (
        await db_connection.execute(
            select(OutboxEvent.published_at, OutboxEvent.attempts).where(
                OutboxEvent.event_id == event_id
            )
        )
    ).one()
    assert row.attempts == 3
    assert row.published_at is None, "失败的事件不得被标记为已投递（不能静默丢弃）"

    # 超过上限后不再自动重试，事件仍留在 outbox 里等人处理
    report = await dispatcher.dispatch_once()
    assert report.claimed == 0


async def test_failed_handler_side_effect_is_rolled_back(
    db_connection: AsyncConnection,
) -> None:
    """消费失败时消费方的写入与去重记录一并撤销，事件可以重投。"""
    event_type = "test.rollback.synced"
    consumer = "test.rollback"
    factory = async_sessionmaker(bind=db_connection)
    handler = RecordingHandler(fail=True)
    dispatcher = _dispatcher(factory, handler, consumer=consumer, event_types=(event_type,))

    await _emit(db_connection, event_type=event_type, aggregate_id="FP-1", payload={})

    await dispatcher.dispatch_once()

    count = (
        await db_connection.execute(
            select(func.count())
            .select_from(ProcessedEvent)
            .where(ProcessedEvent.consumer == consumer)
        )
    ).scalar_one()
    assert count == 0, "消费失败不得留下去重记录（否则事件永远重投不了）"


# ---------------------------------------------------------------------------
# 验收标准 6：去重记录保留 7 天
# ---------------------------------------------------------------------------
async def test_dedup_records_are_retained_for_seven_days(db_session: AsyncSession) -> None:
    consumer = "test.retention"
    now = datetime.now(UTC)
    fresh_id = uuid.uuid4()
    stale_id = uuid.uuid4()
    await db_session.execute(
        insert(ProcessedEvent).values(
            consumer=consumer, event_id=fresh_id, processed_at=now - timedelta(days=6)
        )
    )
    await db_session.execute(
        insert(ProcessedEvent).values(
            consumer=consumer, event_id=stale_id, processed_at=now - timedelta(days=8)
        )
    )

    bus = EventBus(db_session, retention_days=7)
    purged = await bus.purge_expired(now=now)

    assert purged == 1
    remaining = (
        (
            await db_session.execute(
                select(ProcessedEvent.event_id)
                .where(ProcessedEvent.consumer == consumer)
                .order_by(ProcessedEvent.event_id)
            )
        )
        .scalars()
        .all()
    )
    assert remaining == [fresh_id], "保留期内的去重记录不得被清理"


# ---------------------------------------------------------------------------
# 事件通道：初筛结论 → 工单状态流转（design §2.3.1）
# ---------------------------------------------------------------------------
def test_state_graph_covers_the_design_edges() -> None:
    """状态图必须含 design §2.3.1 的全部边。"""
    assert READY in STATE_GRAPH["分析中"]
    assert NEED_INFO in STATE_GRAPH["分析中"]
    assert "失败" in STATE_GRAPH["分析中"]
    assert STATE_GRAPH["待修复·待补充"] == frozenset({"分析中"})
    assert STATE_GRAPH["待修复·已就绪"] == frozenset({"修复中"})
    assert STATE_GRAPH["修复中"] == frozenset({"待评审", "失败"})
    assert STATE_GRAPH["待评审"] == frozenset({"已完成", "修复中"})
    assert STATE_GRAPH["已完成"] == frozenset(), "已完成是终态"


def test_command_transitions_are_a_subset_of_the_state_graph() -> None:
    """命令通道的每条边都必须在状态图里 —— 两张表不会各说各话。"""
    from forgepilot.domain.tickets.transitions import TRANSITIONS

    for (from_status, _command), transition in TRANSITIONS.items():
        if not transition.is_legal:
            continue
        assert transition.to_status in STATE_GRAPH[from_status], (
            f"命令转换 ({from_status} → {transition.to_status}) 不在 design §2.3.1 状态图里"
        )


async def test_triaged_event_moves_ticket_to_ready(db_connection: AsyncConnection) -> None:
    """``ticket.triaged`` 到达 → 工单从「分析中」推进到「待修复·已就绪」。"""
    factory = async_sessionmaker(bind=db_connection)
    ticket_id = await _make_ticket(db_connection, status="分析中")
    await _emit(
        db_connection,
        event_type=TICKET_TRIAGED,
        aggregate_id=str(ticket_id),
        payload={"ticket_id": str(ticket_id), "ready": True, "extracted": {}, "gaps": []},
    )

    dispatcher = OutboxDispatcher(
        factory,
        subscriptions=[
            Subscription(
                name=M2_CONSUMER,
                event_types=(TICKET_TRIAGED,),
                handler=handle_ticket_triaged,
            )
        ],
    )
    report = await dispatcher.dispatch_once()
    assert report.delivered == 1

    row = (
        await db_connection.execute(
            select(Ticket.status, Ticket.version).where(Ticket.id == ticket_id)
        )
    ).one()
    assert row.status == "待修复·已就绪"
    assert row.version == 2


async def test_triaged_event_moves_ticket_to_need_info(
    db_connection: AsyncConnection,
) -> None:
    factory = async_sessionmaker(bind=db_connection)
    ticket_id = await _make_ticket(db_connection, status="分析中")
    await _emit(
        db_connection,
        event_type=TICKET_TRIAGED,
        aggregate_id=str(ticket_id),
        payload={
            "ticket_id": str(ticket_id),
            "ready": False,
            "extracted": {},
            "gaps": [{"field": "reproduce_condition", "reason": "未给复现步骤"}],
        },
    )

    dispatcher = OutboxDispatcher(
        factory,
        subscriptions=[
            Subscription(
                name=M2_CONSUMER,
                event_types=(TICKET_TRIAGED,),
                handler=handle_ticket_triaged,
            )
        ],
    )
    await dispatcher.dispatch_once()

    row = (await db_connection.execute(select(Ticket.status).where(Ticket.id == ticket_id))).one()
    assert row.status == "待修复·待补充"


async def test_triage_failure_moves_ticket_to_failed(db_connection: AsyncConnection) -> None:
    """模型坏数据是**系统原因** → 工单转「失败」，不是「待补充」。"""
    factory = async_sessionmaker(bind=db_connection)
    ticket_id = await _make_ticket(db_connection, status="分析中")
    await _emit(
        db_connection,
        event_type=TICKET_TRIAGED,
        aggregate_id=str(ticket_id),
        payload={
            "ticket_id": str(ticket_id),
            "ready": False,
            "extracted": {},
            "gaps": [],
            "failure_kind": "system",
            "failure_reason": "模型输出无法解析",
        },
    )

    dispatcher = OutboxDispatcher(
        factory,
        subscriptions=[
            Subscription(
                name=M2_CONSUMER,
                event_types=(TICKET_TRIAGED,),
                handler=handle_ticket_triaged,
            )
        ],
    )
    await dispatcher.dispatch_once()

    row = (await db_connection.execute(select(Ticket.status).where(Ticket.id == ticket_id))).one()
    assert row.status == "失败"


async def test_stale_triaged_event_does_not_break_the_ticket(
    db_connection: AsyncConnection,
) -> None:
    """工单已经走到别的状态时，迟到的初筛结论**不改状态**，只记冲突。"""
    factory = async_sessionmaker(bind=db_connection)
    ticket_id = await _make_ticket(db_connection, status="待修复·已就绪")
    await _emit(
        db_connection,
        event_type=TICKET_TRIAGED,
        aggregate_id=str(ticket_id),
        payload={"ticket_id": str(ticket_id), "ready": False, "extracted": {}, "gaps": []},
    )

    dispatcher = OutboxDispatcher(
        factory,
        subscriptions=[
            Subscription(
                name=M2_CONSUMER,
                event_types=(TICKET_TRIAGED,),
                handler=handle_ticket_triaged,
            )
        ],
    )
    report = await dispatcher.dispatch_once()
    assert report.failed == 0, "过期结论不算投递失败"

    row = (
        await db_connection.execute(
            select(Ticket.status, Ticket.version).where(Ticket.id == ticket_id)
        )
    ).one()
    assert row.status == "待修复·已就绪"
    assert row.version == 1


# ---------------------------------------------------------------------------
# 全链路：同步 → 初筛 → 状态流转
# ---------------------------------------------------------------------------
class StubModel:
    """假模型：返回固定的四要素抽取结果。"""

    def __init__(self) -> None:
        self.calls = 0

    async def complete_structured(self, messages: Any, schema: Any) -> Any:
        self.calls += 1
        return schema.model_validate(
            {
                "repairable": True,
                "affected_version": "2.1.0",
                "reproduce_condition": "连续点击三次重试后偶现失败",
                "expected_behavior": "重试成功后不再报错",
                "target_branch": "main",
            }
        )


async def test_sync_to_triage_to_status_chain(db_connection: AsyncConnection) -> None:
    """一条链跑通：ticket.synced → 初筛 → ticket.triaged → 工单状态流转。

    这是之前断掉的那一环 —— 初筛结论过去无处落地，工单永远停在「分析中」。
    """
    factory = async_sessionmaker(bind=db_connection)
    model = StubModel()
    ticket_id = await _make_ticket(db_connection, status="分析中", triage_state="pending")
    await _emit(
        db_connection,
        event_type=TICKET_SYNCED,
        aggregate_id=str(ticket_id),
        payload={"ticket_id": str(ticket_id)},
    )

    dispatcher = OutboxDispatcher(
        factory,
        subscriptions=[
            Subscription(
                name=M3_CONSUMER,
                event_types=(TICKET_SYNCED,),
                handler=TriageConsumer(model),  # type: ignore[arg-type]
            ),
            Subscription(
                name=M2_CONSUMER,
                event_types=(TICKET_TRIAGED,),
                handler=handle_ticket_triaged,
            ),
        ],
    )

    # 第一轮：同步事件 → 初筛 → 产出 ticket.triaged
    report = await dispatcher.dispatch_once()
    assert report.delivered == 1
    assert model.calls == 1

    # 第二轮：初筛结论 → 状态流转
    report = await dispatcher.dispatch_once()
    assert report.delivered == 1

    row = (
        await db_connection.execute(
            select(Ticket.status, Ticket.triage_state).where(Ticket.id == ticket_id)
        )
    ).one()
    assert row.status == "待修复·已就绪"
    assert row.triage_state == "ready"


async def test_already_triaged_ticket_is_not_retriaged(db_connection: AsyncConnection) -> None:
    """已初筛过的工单不再重复调模型。"""
    factory = async_sessionmaker(bind=db_connection)
    model = StubModel()
    ticket_id = await _make_ticket(db_connection, status="待修复·已就绪", triage_state="ready")
    await _emit(
        db_connection,
        event_type=TICKET_SYNCED,
        aggregate_id=str(ticket_id),
        payload={"ticket_id": str(ticket_id)},
    )

    dispatcher = OutboxDispatcher(
        factory,
        subscriptions=[
            Subscription(
                name=M3_CONSUMER,
                event_types=(TICKET_SYNCED,),
                handler=TriageConsumer(model),  # type: ignore[arg-type]
            )
        ],
    )
    await dispatcher.dispatch_once()
    assert model.calls == 0
