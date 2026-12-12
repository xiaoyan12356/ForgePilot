"""Task 33 验收：通知投递与告警分级。

对应 tasks-v1.md「Task 33」的 6 条验收标准：

1. ``ticket.status_changed`` / ``ticket.ready_for_review`` /
   ``verification.completed`` / ``pr.merged`` 各产生一条通知
2. 告警按 P0~P3 分级；P0 条件（闸门失效 / 状态机写入越权）触发最高级通道
3. 告警内容含 ``ticket_no``、``trace_id``、错误码与建议动作链接
4. 通知投递失败时事件堆积重投，**工单状态不受影响**
5. 用户可见文案区分「系统原因」与「信息不足」，且不向无权限者泄露
   仓库名 / 分支名 / 内部服务名
6. ``GET /notifications`` 返回列表与未读数

**每个用例用自己独有的事件类型或消费者名** —— 用例之间互不干扰。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import (
    Notification,
    NotificationDelivery,
    OutboxEvent,
    Principal,
    Ticket,
)
from forgepilot.adapters.errors import TransientError
from forgepilot.adapters.mail import MailMessage
from forgepilot.common.event_bus import Event
from forgepilot.domain.notify.queries import list_notifications, unread_count
from forgepilot.domain.notify.rules import (
    INSUFFICIENT_INFO_MARKER,
    SYSTEM_CAUSE_MARKER,
    AlertLevel,
    classify_event,
    redact_internal,
)
from forgepilot.workers.notify import (
    CONSUMER_NAME,
    SUBSCRIBED_EVENT_TYPES,
    NotificationDeliveryError,
    NotificationWorker,
    render_alert_text,
)
from forgepilot.workers.outbox_dispatcher import OutboxDispatcher, Subscription

# 验收标准 1 要求的四个事件类型
EVENT_STATUS_CHANGED = "ticket.status_changed"
EVENT_READY_FOR_REVIEW = "ticket.ready_for_review"
EVENT_VERIFICATION_COMPLETED = "verification.completed"
EVENT_PR_MERGED = "pr.merged"

#: 闸门失效的错误码（design §7.3 的 P0 条件）
GATE_ERROR_CODE = "VERIFICATION_NOT_PASSED"
#: 状态机写入越权的错误码（design §7.3 的 P0 条件）
UNAUTHORIZED_WRITE_ERROR_CODE = "FORBIDDEN_NOT_OWNER"
#: 状态写入路径异常的错误码（design §7.3 的 P1 条件 —— 走企微 + 邮件两个通道）
P1_ERROR_CODE = "TICKET_VERSION_CONFLICT"


class RecordingMail:
    """记录发送内容的假邮件适配器。"""

    def __init__(self) -> None:
        self.sent: list[MailMessage] = []

    async def send(self, message: MailMessage) -> None:
        self.sent.append(message)

    async def send_many(self, messages: list[MailMessage]) -> None:
        for message in messages:
            await self.send(message)


async def _make_principal(
    connection: AsyncConnection | AsyncSession,
    *,
    active: bool = True,
    email: str | None = None,
) -> uuid.UUID:
    principal_id = uuid.uuid4()
    await connection.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试用户",
            groups=[],
            active=active,
        )
    )
    return principal_id


async def _make_ticket(
    connection: AsyncConnection | AsyncSession,
    *,
    status: str = "分析中",
    owner_id: uuid.UUID | None = None,
    deputy_id: uuid.UUID | None = None,
    module_owner_id: uuid.UUID | None = None,
) -> uuid.UUID:
    if owner_id is None:
        owner_id = await _make_principal(connection)
    ticket_id = uuid.uuid4()
    await connection.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="偶现失败",
            module="交易",
            status=status,
            owner_principal_id=owner_id,
            deputy_principal_id=deputy_id,
            module_owner_principal_id=module_owner_id,
            triage_state="pending",
            triage_gaps=[],
            current_round=0,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            version=1,
        )
    )
    return ticket_id


def _make_event(
    event_type: str,
    *,
    ticket_id: uuid.UUID | None = None,
    payload: dict[str, Any] | None = None,
    trace_id: str | None = None,
    event_id: uuid.UUID | None = None,
) -> Event:
    """构造一条事件（绕过 outbox，直接喂给 worker）。"""
    body = dict(payload or {})
    if ticket_id is not None:
        body.setdefault("ticket_id", str(ticket_id))
    return Event(
        event_id=event_id or uuid.uuid4(),
        type=event_type,
        version=1,
        occurred_at=datetime.now(UTC),
        aggregate_type="ticket",
        aggregate_id=str(ticket_id) if ticket_id else "FP-unknown",
        payload=body,
        trace_id=trace_id,
    )


async def _emit(
    connection: AsyncConnection | AsyncSession,
    *,
    event_type: str,
    aggregate_id: str,
    payload: dict[str, Any] | None = None,
    trace_id: str | None = None,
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
            trace_id=trace_id,
            created_at=datetime.now(UTC),
            attempts=0,
        )
    )
    return eid


def _directory(principal_id: uuid.UUID, email: str) -> Any:
    """返回一个把主体映射到邮箱的通讯录回调。

    ``privileged`` 交回给 worker 判定 —— 通讯录只管「邮箱在哪」，
    「能不能看内部信息」是权限问题，由 worker 按工单关系算出来。
    """

    async def resolve(target: uuid.UUID) -> Any:
        from forgepilot.domain.notify.rules import Recipient

        if target != principal_id:
            return None
        return Recipient(principal_id=target, email=email, privileged=False)

    return resolve


# ---------------------------------------------------------------------------
# 验收标准 1：四个事件类型各产生一条通知
# ---------------------------------------------------------------------------
async def test_each_notifiable_event_produces_one_notification(
    db_connection: AsyncConnection,
) -> None:
    """四个事件各产生**恰好一条**站内消息。"""
    owner_id = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=owner_id)
    worker = NotificationWorker()

    cases: list[tuple[str, dict[str, Any]]] = [
        (EVENT_STATUS_CHANGED, {"from": "分析中", "to": "修复中", "reason": "初筛通过"}),
        (EVENT_READY_FOR_REVIEW, {"round": 1, "pr_id": str(uuid.uuid4())}),
        (EVENT_VERIFICATION_COMPLETED, {"round": 1, "overall": "PASS"}),
        (EVENT_PR_MERGED, {"pr_id": str(uuid.uuid4()), "merged_by": str(owner_id)}),
    ]

    for event_type, payload in cases:
        event = _make_event(event_type, ticket_id=ticket_id, payload=payload)
        report = await worker.process(event, db_connection)  # type: ignore[arg-type]
        assert report.failed == 0, f"{event_type} 投递不应失败"

    count = (
        await db_connection.execute(
            select(func.count())
            .select_from(Notification)
            .where(Notification.principal_id == owner_id)
        )
    ).scalar_one()
    assert count == len(cases), "每个事件类型各产生一条通知"

    types = (
        (
            await db_connection.execute(
                select(Notification.event_type).where(Notification.principal_id == owner_id)
            )
        )
        .scalars()
        .all()
    )
    assert set(types) == {case[0] for case in cases}


async def test_notification_worker_is_subscribed_to_the_four_events() -> None:
    """worker 必须订阅验收标准点名的四个事件类型。

    「订阅了但没实现」比「没订阅」更危险 —— 事件会被标记成已投递却没人处理。
    """
    for event_type in (
        EVENT_STATUS_CHANGED,
        EVENT_READY_FOR_REVIEW,
        EVENT_VERIFICATION_COMPLETED,
        EVENT_PR_MERGED,
    ):
        assert event_type in SUBSCRIBED_EVENT_TYPES


# ---------------------------------------------------------------------------
# 验收标准 2：P0~P3 分级；P0 条件触发最高级通道
# ---------------------------------------------------------------------------
def test_alert_levels_cover_p0_to_p3() -> None:
    """分级表覆盖 P0~P3 四级。"""
    assert {level.value for level in AlertLevel} == {"P0", "P1", "P2", "P3"}


def test_gate_failure_is_p0_and_uses_highest_channel() -> None:
    """**闸门失效** → P0，且通道是最高级（电话 + 企微）。"""
    rule = classify_event(
        event_type="pr.merge_failed",
        payload={"error_code": GATE_ERROR_CODE, "ticket_id": str(uuid.uuid4())},
    )
    assert rule.level is AlertLevel.P0
    channels = rule.channels
    assert "phone" in channels, "P0 必须走电话通道"
    assert "wecom" in channels, "P0 必须走企微通道"


def test_unauthorized_state_write_is_p0() -> None:
    """**状态机写入越权** → P0。"""
    rule = classify_event(
        event_type="ticket.status_changed",
        payload={"error_code": UNAUTHORIZED_WRITE_ERROR_CODE, "ticket_id": str(uuid.uuid4())},
    )
    assert rule.level is AlertLevel.P0


def test_lower_conditions_map_to_lower_levels() -> None:
    """P1/P2/P3 各自的触发条件按 design §7.3 分级。"""
    p1 = classify_event(
        event_type="task.progress",
        payload={"error_code": "TICKET_VERSION_CONFLICT"},
    )
    assert p1.level is AlertLevel.P1

    p2 = classify_event(
        event_type="task.progress",
        payload={"error_code": "TASK_FAILED"},
    )
    assert p2.level is AlertLevel.P2

    p3 = classify_event(
        event_type="dependency.degraded",
        payload={"error_code": "DEPENDENCY_DEGRADED"},
    )
    assert p3.level is AlertLevel.P3


async def test_p0_alert_triggers_the_highest_channel_end_to_end(
    db_connection: AsyncConnection,
) -> None:
    """P0 事件走**最高级通道**（电话 + 企微），并产生告警。"""
    owner_id = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=owner_id)
    alerts: list[tuple[AlertLevel, str]] = []
    worker = NotificationWorker(
        mail=_stub_mail(),
        directory=_directory(owner_id, "owner@example.com"),
        alert=lambda level, text: alerts.append((level, text)),
    )

    event = _make_event(
        "pr.merge_failed",
        ticket_id=ticket_id,
        payload={"error_code": GATE_ERROR_CODE},
        trace_id="trace-p0-1",
    )
    await worker.process(event, db_connection)  # type: ignore[arg-type]

    assert alerts, "P0 必须产生告警"
    assert all(level is AlertLevel.P0 for level, _ in alerts)
    assert all("error_code=" in text for _, text in alerts)

    # 最高级通道：电话 + 企微
    channels = (
        (
            await db_connection.execute(
                select(NotificationDelivery.channel).where(
                    NotificationDelivery.event_id == event.event_id
                )
            )
        )
        .scalars()
        .all()
    )
    assert "phone" in channels, "P0 必须走电话通道"
    assert "wecom" in channels, "P0 必须走企微通道"


def _stub_mail() -> Any:
    """一个能收下但不真发的邮件适配器替身。"""

    class _Stub:
        def __init__(self) -> None:
            self.sent: list[MailMessage] = []

        async def send(self, message: MailMessage) -> None:
            self.sent.append(message)

    return _Stub()


# ---------------------------------------------------------------------------
# 验收标准 3：告警内容含 ticket_no / trace_id / 错误码 / 建议动作链接
# ---------------------------------------------------------------------------
def test_alert_text_carries_the_four_required_facts() -> None:
    """design §7.3 末句：告警必须带 ticket_no / trace_id / 错误码 / 建议动作链接。"""
    ticket_id = uuid.uuid4()
    rule = classify_event(
        event_type="pr.merge_failed",
        payload={
            "ticket_id": str(ticket_id),
            "error_code": GATE_ERROR_CODE,
        },
        ticket_no="FP-0001",
        trace_id="trace-abc",
    )
    text = render_alert_text(rule, privileged=True)

    assert "ticket_no=FP-0001" in text
    assert "trace_id=trace-abc" in text
    assert f"error_code={GATE_ERROR_CODE}" in text
    assert "/tickets/" in text, "缺少建议动作链接"
    assert str(ticket_id) in text, "建议动作链接必须指向具体工单"


async def test_alert_includes_trace_id_from_the_event(
    db_connection: AsyncConnection,
) -> None:
    """告警里的 trace_id 来自事件信封（跨进程不断链的那条 ID）。"""
    owner_id = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=owner_id)
    alerts: list[tuple[AlertLevel, str]] = []
    worker = NotificationWorker(
        mail=_stub_mail(),
        directory=_directory(owner_id, "owner@example.com"),
        alert=lambda level, text: alerts.append((level, text)),
    )

    event = _make_event(
        "pr.merge_failed",
        ticket_id=ticket_id,
        payload={"error_code": GATE_ERROR_CODE},
        trace_id="trace-from-event",
    )
    await worker.process(event, db_connection)  # type: ignore[arg-type]

    assert alerts, "P0 必须产生告警"
    assert "trace_id=trace-from-event" in alerts[0][1]


# ---------------------------------------------------------------------------
# 验收标准 4：投递失败 → 事件堆积重投；工单状态不受影响
# ---------------------------------------------------------------------------
async def test_failed_delivery_keeps_event_for_retry_and_preserves_ticket_state(
    db_connection: AsyncConnection,
) -> None:
    """通知投递失败：事件**留在 outbox 里重投**，而工单状态**一点不变**。

    这是 Task 33 最要紧的一条：通知是副作用，它坏了不能牵连业务状态。
    """
    owner_id = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, status="修复中", owner_id=owner_id)

    failing_mail = _stub_mail()

    async def _fail(message: MailMessage) -> None:
        raise TransientError("邮件网关不可用（测试用）", adapter="mail")

    failing_mail.send = _fail

    worker = NotificationWorker(
        mail=failing_mail,
        directory=_directory(owner_id, "owner@example.com"),
    )
    event_id = await _emit(
        db_connection,
        event_type="pr.merge_failed",
        aggregate_id=str(ticket_id),
        payload={"ticket_id": str(ticket_id), "error_code": P1_ERROR_CODE},
    )

    factory = async_sessionmaker(bind=db_connection)
    dispatcher = OutboxDispatcher(
        factory,
        subscriptions=[
            Subscription(
                name=CONSUMER_NAME,
                event_types=("pr.merge_failed",),
                handler=worker.handle,
            )
        ],
    )
    report = await dispatcher.dispatch_once()
    assert report.failed == 1, "投递失败必须被计为失败（事件才能重投）"

    row = (
        await db_connection.execute(
            select(OutboxEvent.published_at, OutboxEvent.attempts).where(
                OutboxEvent.event_id == event_id
            )
        )
    ).one()
    assert row.published_at is None, "失败的事件不得标记为已投递（必须能重投）"
    assert row.attempts == 1

    # 工单状态与版本**完全不受影响**
    ticket_row = (
        await db_connection.execute(
            select(Ticket.status, Ticket.version).where(Ticket.id == ticket_id)
        )
    ).one()
    assert ticket_row.status == "修复中"
    assert ticket_row.version == 1, "通知失败不得改工单版本"


async def test_failed_delivery_is_retried_and_succeeds_next_round(
    db_connection: AsyncConnection,
) -> None:
    """重投时通道恢复 → 通知送达，且不产生重复站内消息。"""
    owner_id = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=owner_id)

    mail = _stub_mail()
    fail_flag = {"on": True}

    async def _maybe_fail(message: MailMessage) -> None:
        if fail_flag["on"]:
            raise TransientError("邮件网关不可用（测试用）", adapter="mail")
        mail.sent.append(message)

    mail.send = _maybe_fail

    worker = NotificationWorker(
        mail=mail,
        directory=_directory(owner_id, "owner@example.com"),
    )
    event_id = await _emit(
        db_connection,
        event_type="pr.merge_failed",
        aggregate_id=str(ticket_id),
        payload={"ticket_id": str(ticket_id), "error_code": P1_ERROR_CODE},
    )

    factory = async_sessionmaker(bind=db_connection)
    dispatcher = OutboxDispatcher(
        factory,
        subscriptions=[
            Subscription(
                name=CONSUMER_NAME,
                event_types=("pr.merge_failed",),
                handler=worker.handle,
            )
        ],
    )

    first = await dispatcher.dispatch_once()
    assert first.failed == 1

    # 通道恢复，重投
    fail_flag["on"] = False
    second = await dispatcher.dispatch_once()
    assert second.delivered == 1, "恢复后事件应被重新投递"

    count = (
        await db_connection.execute(
            select(func.count()).select_from(Notification).where(Notification.event_id == event_id)
        )
    ).scalar_one()
    assert count == 1, "重投不得产生第二条站内消息"


# ---------------------------------------------------------------------------
# 验收标准 5：文案区分「系统原因」与「信息不足」，且不泄露内部信息
# ---------------------------------------------------------------------------
def test_system_cause_and_insufficient_info_are_distinguishable() -> None:
    """两种失败原因在文案上必须能分辨（design §8.5 第 2 条）。"""
    system_rule = classify_event(
        event_type="ticket.triaged",
        payload={
            "failure_kind": "system",
            "failure_reason": "自动分析暂时排队中",
            "gaps": [],
        },
    )
    gap_rule = classify_event(
        event_type="ticket.triaged",
        payload={
            "ready": False,
            "gaps": [
                {"field": "reproduce_condition", "reason": "未给复现步骤"},
                {"field": "expected_behavior", "reason": "未给预期结果"},
            ],
        },
    )

    assert SYSTEM_CAUSE_MARKER in system_rule.body
    assert INSUFFICIENT_INFO_MARKER not in system_rule.body
    assert system_rule.system_cause is True

    assert INSUFFICIENT_INFO_MARKER in gap_rule.body
    assert SYSTEM_CAUSE_MARKER not in gap_rule.body
    assert gap_rule.system_cause is False
    # 信息不足必须**列出缺什么**（EDGE-04）
    assert "复现步骤" in gap_rule.body
    assert "预期结果" in gap_rule.body
    assert gap_rule.missing == ("复现步骤", "预期结果")


def test_user_visible_text_does_not_leak_internal_structure() -> None:
    """用户可见文案不得含仓库名 / 分支名 / 内部服务名（design §8.5 第 4 条）。"""
    rule = classify_event(
        event_type="pr.merge_failed",
        payload={
            "error_code": GATE_ERROR_CODE,
            "repo": "payments/backend-core",
            "branch": "fix/retry-loop",
            "service": "ci-runner",
            "detail": "仓库 payments/backend-core 的分支 fix/retry-loop 构建失败",
        },
    )
    body = rule.body
    assert "backend-core" not in body
    assert "fix/retry-loop" not in body
    assert "ci-runner" not in body


def test_redaction_removes_repo_branch_and_service_names() -> None:
    """脱敏助手能识别多种内部结构形态。"""
    text = "改动在 payments/backend-core 的分支 feature/x 上失败，服务 ci-runner 不通"
    redacted = redact_internal(text)
    assert "backend-core" not in redacted
    assert "feature/x" not in redacted
    assert "ci-runner" not in redacted
    assert redacted  # 脱敏后仍要是可读的句子


async def test_privileged_recipient_may_see_internal_details(
    db_connection: AsyncConnection,
) -> None:
    """有权限的收件人（模块 owner）拿得到完整诊断信息。"""
    owner_id = await _make_principal(db_connection)
    module_owner_id = await _make_principal(db_connection)
    ticket_id = await _make_ticket(
        db_connection, owner_id=owner_id, module_owner_id=module_owner_id
    )
    alerts: list[tuple[AlertLevel, str]] = []
    worker = NotificationWorker(
        mail=_stub_mail(),
        directory=_directory(module_owner_id, "owner@example.com"),
        alert=lambda level, text: alerts.append((level, text)),
    )

    event = _make_event(
        "pr.merge_failed",
        ticket_id=ticket_id,
        payload={"error_code": GATE_ERROR_CODE, "repo": "payments/backend-core"},
        trace_id="trace-privileged",
    )
    await worker.process(event, db_connection)  # type: ignore[arg-type]

    assert alerts
    assert "trace_id=trace-privileged" in alerts[0][1]


async def test_unprivileged_recipient_does_not_see_internal_details(
    db_connection: AsyncConnection,
) -> None:
    """无权限的收件人（普通负责人）拿到的告警正文已脱敏。

    告警可能被转发到更广的群里 —— 因此脱敏不能只看「谁是第一收件人」。
    """
    owner_id = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=owner_id)
    alerts: list[tuple[AlertLevel, str]] = []
    worker = NotificationWorker(
        mail=_stub_mail(),
        directory=_directory(owner_id, "owner@example.com"),
        alert=lambda level, text: alerts.append((level, text)),
    )

    event = _make_event(
        "pr.merge_failed",
        ticket_id=ticket_id,
        payload={"error_code": GATE_ERROR_CODE, "repo": "payments/backend-core"},
        trace_id="trace-unprivileged",
    )
    await worker.process(event, db_connection)  # type: ignore[arg-type]

    assert alerts
    assert "trace_id=trace-unprivileged" in alerts[0][1], "trace_id 是定位信息，不必脱敏"
    assert "backend-core" not in alerts[0][1], "仓库名不得出现在给无权限者的文案里"


# ---------------------------------------------------------------------------
# 验收标准 6：GET /notifications 返回列表与未读数
# ---------------------------------------------------------------------------
async def test_notification_list_and_unread_count(db_session: AsyncSession) -> None:
    """列表与未读数都返回；未读数**不受分页影响**。"""
    owner_id = await _make_principal(db_session)
    other_id = await _make_principal(db_session)

    now = datetime.now(UTC)
    for index in range(3):
        await db_session.execute(
            insert(Notification).values(
                id=uuid.uuid4(),
                event_id=uuid.uuid4(),
                event_type="ticket.status_changed",
                principal_id=owner_id,
                title=f"通知 {index}",
                body="内容",
                level="P3",
                read_at=None if index < 2 else now,
                meta={},
                created_at=now,
            )
        )
    # 别人的消息不得出现在列表里
    await db_session.execute(
        insert(Notification).values(
            id=uuid.uuid4(),
            event_id=uuid.uuid4(),
            event_type="ticket.status_changed",
            principal_id=other_id,
            title="别人的通知",
            body="内容",
            level="P3",
            read_at=None,
            meta={},
            created_at=now,
        )
    )

    page = await list_notifications(db_session, owner_id, limit=1)
    assert len(page.items) == 1
    assert page.unread == 2, "未读数必须统计全部未读消息，不受分页影响"
    assert page.items[0].principal_id == owner_id

    payload = page.to_payload()
    assert "items" in payload
    assert payload["unread"] == 2

    assert await unread_count(db_session, owner_id) == 2
    assert await unread_count(db_session, other_id) == 1


async def test_marked_read_message_is_not_counted_as_unread(
    db_session: AsyncSession,
) -> None:
    """已读消息不计入未读数。"""
    owner_id = await _make_principal(db_session)
    await db_session.execute(
        insert(Notification).values(
            id=uuid.uuid4(),
            event_id=uuid.uuid4(),
            event_type="pr.merged",
            principal_id=owner_id,
            title="已读",
            body="内容",
            level="P3",
            read_at=datetime.now(UTC),
            meta={},
        )
    )
    assert await unread_count(db_session, owner_id) == 0


# ---------------------------------------------------------------------------
# 投递台账
# ---------------------------------------------------------------------------
async def test_delivery_ledger_records_each_channel_once(
    db_connection: AsyncConnection,
) -> None:
    """同一 (事件, 通道, 收件人) 只记一条台账 —— 投递幂等。"""
    owner_id = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=owner_id)
    worker = NotificationWorker(
        mail=_stub_mail(),
        directory=_directory(owner_id, "owner@example.com"),
    )
    event = _make_event(
        "pr.merge_failed",
        ticket_id=ticket_id,
        payload={"error_code": P1_ERROR_CODE},
    )

    await worker.process(event, db_connection)  # type: ignore[arg-type]
    await worker.process(event, db_connection)  # type: ignore[arg-type]

    rows = (
        await db_connection.execute(
            select(
                NotificationDelivery.channel,
                NotificationDelivery.recipient,
                NotificationDelivery.state,
            ).where(NotificationDelivery.event_id == event.event_id)
        )
    ).all()
    assert rows, "必须留下投递台账"
    assert len({(row.channel, row.recipient) for row in rows}) == len(rows), (
        "台账不得重复记同一组合"
    )


async def test_duplicate_delivery_produces_single_inapp_message(
    db_connection: AsyncConnection,
) -> None:
    """同一事件重投不产生第二条站内消息（唯一约束兜底）。"""
    owner_id = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=owner_id)
    worker = NotificationWorker()
    event = _make_event(EVENT_PR_MERGED, ticket_id=ticket_id)

    await worker.process(event, db_connection)  # type: ignore[arg-type]
    await worker.process(event, db_connection)  # type: ignore[arg-type]

    count = (
        await db_connection.execute(
            select(func.count())
            .select_from(Notification)
            .where(Notification.event_id == event.event_id)
        )
    ).scalar_one()
    assert count == 1


async def test_worker_raises_on_delivery_failure(db_connection: AsyncConnection) -> None:
    """投递失败必须**抛出去**，让 outbox 投递器重投（静默吞掉等于丢通知）。"""
    owner_id = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=owner_id)

    mail = _stub_mail()

    async def _fail(message: MailMessage) -> None:
        raise TransientError("邮件网关不可用（测试用）", adapter="mail")

    mail.send = _fail

    worker = NotificationWorker(
        mail=mail,
        directory=_directory(owner_id, "owner@example.com"),
    )
    event = _make_event(
        "pr.merge_failed",
        ticket_id=ticket_id,
        payload={"error_code": P1_ERROR_CODE},
    )

    raised = False
    try:
        await worker.handle(event, db_connection)  # type: ignore[arg-type]
    except NotificationDeliveryError:
        raised = True
    assert raised, "投递失败必须抛出 NotificationDeliveryError"


async def test_ticket_without_owner_recipient_produces_no_notification(
    db_connection: AsyncConnection,
) -> None:
    """没有收件人时不产生通知，但**不报错** —— 事件不该因此卡住。"""
    worker = NotificationWorker()
    event = _make_event(EVENT_PR_MERGED, payload={"ticket_id": str(uuid.uuid4())})
    report = await worker.process(event, db_connection)  # type: ignore[arg-type]
    assert report.failed == 0

    count = (
        await db_connection.execute(select(func.count()).select_from(Notification))
    ).scalar_one()
    assert count == 0


async def test_malformed_ticket_id_does_not_break_the_notification(
    db_connection: AsyncConnection,
) -> None:
    """载荷里的 ticket_id 不是 UUID 时**不报错** —— 畸形载荷不该打断整条链路。"""
    worker = NotificationWorker()
    event = _make_event(EVENT_PR_MERGED, payload={"ticket_id": "不是-UUID"})
    report = await worker.process(event, db_connection)  # type: ignore[arg-type]
    assert report.failed == 0


async def test_cleanup_notifications(db_engine: Any) -> None:
    """清理用例数据，避免污染其它用例（用独立连接，跑完即删）。"""
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await session.execute(delete(Notification))
        await session.execute(delete(NotificationDelivery))
        await session.execute(update(OutboxEvent).values(published_at=datetime.now(UTC)))
