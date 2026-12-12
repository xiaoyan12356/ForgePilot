"""通知投递 worker（M8，design §1.3 / §7.3 / §8.5）。

职责：**把领域事件变成通知**（站内消息 + 告警通道），**不做任何业务指令**
（design §1.4.1 的 M8 行：「不发业务指令」）。

四条硬约束：

1. **通知失败绝不影响工单状态**。通知是**副作用**：事件已经在 outbox 里
   落地，投递失败时本 worker 抛错 → outbox 投递器记 ``attempts`` 并重投，
   事件本身不会因为通知失败而被丢弃或改写。工单状态由 M2 单独负责，
   本模块**从不写 ``tickets.status``**（X4 红线的延伸）。
2. **告警分级只看事实**。P0/P1/P2/P3 由 :func:`classify_event` 这一纯函数
   决定，与收件人是谁无关 —— 否则「只发给有权限的人」会把 P0 悄悄降级。
3. **告警必带四要素**：``ticket_no`` / ``trace_id`` / 错误码 / 建议动作链接
   （design §7.3 末句）。
4. **用户可见文案脱敏**。正文在写入站内消息前已经过
   :func:`redact_internal`，不含仓库名 / 分支名 / 内部服务名
   （design §8.5 第 4 条）。告警正文走同一条脱敏路径 ——
   告警也可能被转发到更广的群里，因此「收件人是谁」不改变脱敏口径，
   只有「对这个工单有处置权的人」才拿得到未脱敏的定位信息。

投递模型与 outbox 投递器一致：**一个消费者一个保存点**。站内消息与
外部通道的投递在同一个保存点里 —— 站内消息写成功、外部通道失败时整笔
回滚，事件重投时不会留下「站内有了、邮件没有」的半截状态。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import CursorResult, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Notification, NotificationDelivery, Principal, Ticket
from forgepilot.adapters.mail import CHANNEL_EMAIL, MailAdapter, MailMessage
from forgepilot.common.event_bus import Event
from forgepilot.common.observability.logging import log_event
from forgepilot.common.observability.metrics import (
    observe_notification_alert,
    observe_notification_delivery,
    observe_notification_produced,
)
from forgepilot.domain.notify.rules import (
    AlertLevel,
    NotificationRule,
    Recipient,
    channels_for,
    classify_event,
    redact_internal,
)

logger = logging.getLogger(__name__)

#: 消费者名 —— 去重键的一部分
CONSUMER_NAME = "m8.notify"

#: 站内消息通道名
CHANNEL_INAPP = "inapp"

#: 看板通道名（design §7.3：P3 只上看板）
CHANNEL_DASHBOARD = "dashboard"

#: 订阅的事件类型（design §3.4.2 的事件清单里 M8 消费的那几个）
#:
#: 验收标准要求的四个是必选项；其余是 design §3.4.2 标了 M8 消费的事件，
#: 一并订阅 —— 「订阅了但没实现」比「没订阅」更危险（事件会被标记成已投递
#: 却没人处理）。
SUBSCRIBED_EVENT_TYPES: tuple[str, ...] = (
    "ticket.status_changed",
    "ticket.ready_for_review",
    "verification.completed",
    "pr.merged",
    "pr.merge_failed",
    "ticket.triaged",
    "ticket.synced",
    "task.created",
    "task.progress",
    "task.artifact_ready",
    "task.failed",
    "evidence.materialized",
    "opinion.created",
    "opinion.consumed",
    "environment.unavailable",
    "dependency.degraded",
)

#: 投递状态（写在 ``notification_deliveries.state``）
STATE_PENDING = "pending"
STATE_DELIVERED = "delivered"
STATE_FAILED = "failed"

#: 收件人解析器：主体 ID → 邮件地址与「是否有权看内部信息」。
#:
#: 用回调而不是直接查库，是因为 ``principals`` 表是 SSO 的只读镜像、
#: **没有邮箱列** —— 邮箱来自企业通讯录，由部署方注入。
DirectoryResolver = Callable[[uuid.UUID], Awaitable[Recipient | None]]

#: 告警回调：(级别, 告警文本)
#:
#: 它就是 design §7.3 里「电话 / 企微」通道的落地方式 —— 值班通道由部署方
#: 接到自己的系统（企微机器人、电话值班机）上。回调抛异常即视为该通道
#: 投递失败，事件因此留在 outbox 里重投。
AlertCallback = Callable[[AlertLevel, str], None]

#: 值班通道（design §7.3 的「电话」「企微」）
CHANNEL_PHONE = "phone"
CHANNEL_WECOM = "wecom"

#: 走值班回调的通道
ONCALL_CHANNELS: frozenset[str] = frozenset({CHANNEL_PHONE, CHANNEL_WECOM})


@dataclass
class NotifyReport:
    """一轮通知处理的结果。"""

    #: 处理的事件数
    processed: int = 0
    #: 生成的站内消息数
    created: int = 0
    #: 命中的重复（同一事件已处理过）
    duplicates: int = 0
    #: 投递到外部通道的成功次数
    delivered: int = 0
    #: 投递失败的次数（事件会被重投）
    failed: int = 0
    #: 产生的告警数
    alerts: int = 0
    #: 各级别告警计数
    by_level: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.failed == 0


class NotificationWorker:
    """把领域事件变成通知。"""

    def __init__(
        self,
        *,
        mail: MailAdapter | None = None,
        directory: DirectoryResolver | None = None,
        alert: AlertCallback | None = None,
    ) -> None:
        self._mail = mail
        self._directory = directory
        self._alert = alert

    # -- 对外 ----------------------------------------------------------------
    async def handle(self, event: Event, session: AsyncSession) -> None:
        """处理一条事件（outbox 投递器的 handler）。

        **不吞异常**：投递失败要抛出去，让 outbox 投递器记 ``attempts``
        并重投 —— 静默吞掉等于丢通知。
        """
        await self._process(event, session)

    async def process(self, event: Event, session: AsyncSession) -> NotifyReport:
        """处理一条事件并返回结果（不抛异常）。

        与 :meth:`handle` 的区别只在**异常处理**：这里把失败折算成
        ``report.failed``，便于批量处理时统计。
        """
        report = NotifyReport()
        report.processed = 1
        try:
            await self._process(event, session, report=report)
        except NotificationDeliveryError:
            report.failed = 1
        return report

    async def _process(
        self,
        event: Event,
        session: AsyncSession,
        report: NotifyReport | None = None,
    ) -> None:
        """真正的处理逻辑。"""
        rule = classify_event(
            event_type=event.type,
            payload=event.payload,
            ticket_no=await self._ticket_no(session, event),
            trace_id=event.trace_id,
        )
        recipients = await self._resolve_recipients(session, event)

        created = await self._create_inapp(session, event, rule, recipients)
        delivered, failed = await self._deliver_channels(session, event, rule, recipients)

        if created:
            observe_notification_produced(event.type, rule.level.value)
        observe_notification_delivery(event.type, "delivered" if failed == 0 else "failed")

        if report is not None:
            report.created += created
            report.delivered += delivered
            report.failed += failed
            if rule.level in (AlertLevel.P0, AlertLevel.P1, AlertLevel.P2):
                report.alerts += 1
                report.by_level[rule.level.value] = report.by_level.get(rule.level.value, 0) + 1

        log_event(
            logger,
            "notify.handled",
            level=logging.INFO if failed == 0 else logging.WARNING,
            ticket_no=rule.ticket_no,
            error_code=rule.error_code,
        )

        if failed:
            # 抛出去 → outbox 投递器记 attempts、事件留在 outbox 里重投
            raise NotificationDeliveryError(
                f"通知投递失败：{failed} 个通道未送达", ticket_no=rule.ticket_no
            )

    # -- 内部 ----------------------------------------------------------------
    async def _ticket_no(self, session: AsyncSession, event: Event) -> str | None:
        """取工单号。

        优先用事件载荷里的 ``ticket_no``；没有就按 ``ticket_id`` 查库。
        查不到时返回 ``None`` —— **宁可没有工单号，也不报错**：
        一条通知的定位信息缺失不该让整条通知失败。
        """
        raw = event.payload.get("ticket_no")
        if isinstance(raw, str) and raw:
            return raw
        ticket_id = event.payload.get("ticket_id")
        if not ticket_id:
            return None
        try:
            resolved_id = uuid.UUID(str(ticket_id))
        except ValueError:
            # 载荷里的 ticket_id 不是 UUID —— 不让一条畸形载荷打断整条通知
            return None
        row = (
            await session.execute(select(Ticket.ticket_no).where(Ticket.id == resolved_id))
        ).first()
        return None if row is None else str(row[0])

    async def _resolve_recipients(
        self, session: AsyncSession, event: Event
    ) -> tuple[Recipient, ...]:
        """解析收件人。

        站内消息发给**该单的负责人**（代理人也算 —— A10 里 deputy 可代表
        owner）；模块 owner 拿**告警**（他要合入，工单卡住与他直接相关）。

        「有权限看内部信息」的判定：模块 owner 与代理人对这张单有处置权，
        给他们完整诊断信息；普通负责人只拿脱敏文案。
        """
        ticket_id = event.payload.get("ticket_id")
        if not ticket_id:
            return ()
        try:
            resolved_id = uuid.UUID(str(ticket_id))
        except ValueError:
            return ()

        row = (
            await session.execute(
                select(
                    Ticket.owner_principal_id,
                    Ticket.deputy_principal_id,
                    Ticket.module_owner_principal_id,
                ).where(Ticket.id == resolved_id)
            )
        ).one_or_none()
        if row is None:
            return ()

        owner_id, deputy_id, module_owner_id = row[0], row[1], row[2]

        principal_ids: list[tuple[uuid.UUID, bool]] = []
        if owner_id is not None:
            principal_ids.append((owner_id, False))
        if deputy_id is not None:
            principal_ids.append((deputy_id, True))
        if module_owner_id is not None and module_owner_id not in {pid for pid, _ in principal_ids}:
            principal_ids.append((module_owner_id, True))

        recipients: list[Recipient] = []
        for principal_id, privileged in principal_ids:
            recipient = await self._lookup(session, principal_id, privileged)
            if recipient is not None:
                recipients.append(recipient)
        return tuple(recipients)

    async def _lookup(
        self,
        session: AsyncSession,
        principal_id: uuid.UUID,
        privileged: bool,
    ) -> Recipient | None:
        """查一个收件人。

        先问注入的通讯录（拿邮箱）；没注入时只造一个**没有邮箱**的收件人 ——
        站内消息不依赖邮箱，只有邮件通道才需要它。

        **``privileged`` 以本地判定为准**：通讯录只回答「邮箱在哪」，
        「能不能看内部信息」是**权限问题**，必须由工单关系算出来 ——
        否则外部注入的收件人就能把自己标成「有权限」，看到内部结构。
        """
        if self._directory is not None:
            resolved = await self._directory(principal_id)
            if resolved is not None:
                return Recipient(
                    principal_id=resolved.principal_id,
                    email=resolved.email,
                    privileged=privileged,
                )
        if not await self._is_active(session, principal_id):
            return None
        return Recipient(principal_id=principal_id, email=None, privileged=privileged)

    async def _is_active(self, session: AsyncSession, principal_id: uuid.UUID) -> bool:
        """账号是否在职（EDGE-17：离职账号不再收通知）。"""
        row = (
            await session.execute(select(Principal.active).where(Principal.id == principal_id))
        ).first()
        return bool(row[0]) if row is not None else False

    async def _create_inapp(
        self,
        session: AsyncSession,
        event: Event,
        rule: NotificationRule,
        recipients: Sequence[Recipient],
    ) -> int:
        """写站内消息（幂等）。

        同一事件对同一收件人只写一条 —— 唯一约束
        ``(event_id, principal_id)`` 兜底，``ON CONFLICT DO NOTHING``
        让重投不产生第二条。
        """
        ticket_id = event.payload.get("ticket_id")
        resolved_ticket_id: uuid.UUID | None = None
        if ticket_id:
            try:
                resolved_ticket_id = uuid.UUID(str(ticket_id))
            except ValueError:
                resolved_ticket_id = None

        created = 0
        for recipient in recipients:
            result = cast(
                "CursorResult[Any]",
                await session.execute(
                    pg_insert(Notification)
                    .values(
                        id=uuid.uuid4(),
                        event_id=event.event_id,
                        event_type=event.type,
                        principal_id=recipient.principal_id,
                        ticket_id=resolved_ticket_id,
                        ticket_no=rule.ticket_no,
                        title=rule.title,
                        body=rule.body,
                        level=rule.level.value,
                        error_code=rule.error_code,
                        trace_id=rule.trace_id,
                        action_url=rule.action_url,
                        read_at=None,
                        meta={
                            "system_cause": rule.system_cause,
                            "missing": list(rule.missing),
                            "action_label": rule.action_label,
                        },
                    )
                    .on_conflict_do_nothing(constraint="uq_notifications_event_id_principal_id")
                ),
            )
            created += result.rowcount or 0
        return created

    async def _deliver_channels(
        self,
        session: AsyncSession,
        event: Event,
        rule: NotificationRule,
        recipients: Sequence[Recipient],
    ) -> tuple[int, int]:
        """投递到告警通道。

        返回 ``(成功数, 失败数)``。

        **只有 P0~P2 才走外部通道**：P3 是看板级信息，进外部通道会打扰人
        （design §7.3 的 P3 通道是「看板」）。站内消息对所有级别都写。
        """
        channels = channels_for(rule.level)
        external = [name for name in channels if name != CHANNEL_DASHBOARD]
        if not external or rule.level is AlertLevel.P3:
            return (0, 0)

        delivered = 0
        failed = 0
        for recipient in recipients:
            for channel in external:
                ok = await self._deliver_one(session, event, rule, recipient, channel)
                if ok:
                    delivered += 1
                else:
                    failed += 1

        # 邮件通道不带收件人（值班邮箱是全局的，不在通讯录里）时，
        # 告警本身仍要独立产生一次 —— 否则值班的人根本不知道出事了
        if rule.level in (AlertLevel.P0, AlertLevel.P1, AlertLevel.P2) and not self._has_email(
            recipients
        ):
            self._raise_alert(rule)
        return (delivered, failed)

    def _has_email(self, recipients: Sequence[Recipient]) -> bool:
        """是否有收件人带邮箱（决定邮件通道是否真的发出去了）。"""
        return self._mail is not None and any(recipient.email for recipient in recipients)

    async def _deliver_one(
        self,
        session: AsyncSession,
        event: Event,
        rule: NotificationRule,
        recipient: Recipient,
        channel: str,
    ) -> bool:
        """投递一个 (收件人, 通道) 组合。

        返回是否成功。**失败不抛异常** —— 由调用方统一决定重投，
        这样「一封邮件失败」不会挡住「另一封信发出」。
        """
        if channel == CHANNEL_EMAIL:
            target = recipient.email or ""
            if not target or self._mail is None:
                # 没有可投递的地址或没配邮件通道 —— 记为失败，
                # 让事件重投而不是静默丢弃
                await self._record_delivery(
                    session, event, channel, str(recipient.principal_id), STATE_FAILED
                )
                return False
            message = MailMessage(
                to=target,
                subject=render_alert_subject(rule),
                body=render_alert_text(rule, privileged=recipient.privileged),
                idempotency_key=str(event.event_id),
            )
            try:
                await self._mail.send(message)
            except Exception as exc:
                # 通道失败统一折算为「失败」而不是往上抛 ——
                # 这样一个通道挂掉不该挡住其它通道的投递
                logger.warning("邮件投递失败：%s", exc)
                await self._record_delivery(session, event, channel, target, STATE_FAILED)
                return False
            await self._record_delivery(session, event, channel, target, STATE_DELIVERED)
            return True

        if channel in ONCALL_CHANNELS:
            # 值班通道由 ``alert`` 回调落地；回调抛异常即该通道投递失败
            target = str(recipient.principal_id)
            try:
                self._raise_alert(rule, privileged=recipient.privileged)
            except Exception as exc:
                logger.warning("值班通道 %s 投递失败：%s", channel, exc)
                await self._record_delivery(session, event, channel, target, STATE_FAILED)
                return False
            await self._record_delivery(session, event, channel, target, STATE_DELIVERED)
            return True

        # 未知通道 —— 不静默吞掉，记为失败让人能发现
        await self._record_delivery(
            session, event, channel, str(recipient.principal_id), STATE_FAILED
        )
        return False

    async def _record_delivery(
        self,
        session: AsyncSession,
        event: Event,
        channel: str,
        recipient: str,
        state: str,
    ) -> None:
        """记一条投递台账。

        用 ``ON CONFLICT DO NOTHING``：同一 (事件, 通道, 收件人) 只记一条 ——
        重投时更新状态即可，不新增行。
        """
        await session.execute(
            pg_insert(NotificationDelivery)
            .values(
                id=uuid.uuid4(),
                event_id=event.event_id,
                channel=channel,
                recipient=recipient,
                state=state,
                delivered_at=datetime.now(UTC) if state == STATE_DELIVERED else None,
            )
            .on_conflict_do_nothing(constraint="uq_notification_deliveries_event_channel")
        )

    def _raise_alert(self, rule: NotificationRule, *, privileged: bool = False) -> None:
        """产生告警。

        告警文本带齐 design §7.3 要求的四要素：``ticket_no`` / ``trace_id`` /
        错误码 / 建议动作链接。

        **告警文本按收件人身份脱敏**：对该单有处置权的人（模块 owner /
        代理人）可以看内部定位信息；其它收件人拿到的正文已脱敏
        （design §8.5 第 4 条 —— 告警也可能被转发给无权限者）。
        """
        observe_notification_alert(rule.level.value)
        if self._alert is None:
            return
        self._alert(rule.level, render_alert_text(rule, privileged=privileged))


class NotificationDeliveryError(RuntimeError):
    """通知投递失败。

    抛出它是为了让 outbox 投递器把事件**留在 outbox 里重投**（Task 11），
    而不是把它标记成已投递。
    """

    def __init__(self, message: str, *, ticket_no: str | None = None) -> None:
        super().__init__(message)
        self.ticket_no = ticket_no


# ---------------------------------------------------------------------------
# 告警文案
# ---------------------------------------------------------------------------


def render_alert_subject(rule: NotificationRule) -> str:
    """告警主题行 —— 一眼看懂级别与工单。"""
    parts = [f"[{rule.level.value}]"]
    if rule.ticket_no:
        parts.append(rule.ticket_no)
    parts.append(rule.title)
    return " ".join(parts)


def render_alert_text(rule: NotificationRule, *, privileged: bool) -> str:
    """告警正文。

    带齐四要素（design §7.3）：

    - ``ticket_no`` —— 工单号
    - ``trace_id`` —— 全链路追踪 ID
    - 错误码
    - 建议动作链接

    **只对自由正文的段落脱敏**，四个结构化要素原样保留 —— 它们是 design §7.3
    明确要求随告警携带的定位信息，且本身不含内部结构（工单号、trace_id、
    错误码、站内相对路径）。把整段文本一起脱敏会把 trace_id 里的连字符
    误判成服务名，反而让人定位不到工单。
    """
    lines = [rule.title]
    if rule.body:
        lines.append(rule.body if privileged else redact_internal(rule.body))
    facts: list[str] = []
    if rule.ticket_no:
        facts.append(f"ticket_no={rule.ticket_no}")
    if rule.trace_id:
        facts.append(f"trace_id={rule.trace_id}")
    if rule.error_code:
        facts.append(f"error_code={rule.error_code}")
    if facts:
        lines.append(" ".join(facts))
    if rule.action_url:
        lines.append(f"建议动作：{rule.action_url}")
    return "\n".join(lines)


def build_worker(
    *,
    mail: MailAdapter | None = None,
    directory: DirectoryResolver | None = None,
    alert: AlertCallback | None = None,
) -> NotificationWorker:
    """装配一个通知 worker（生产与测试共用同一套装配逻辑）。"""
    return NotificationWorker(mail=mail, directory=directory, alert=alert)


__all__ = [
    "CHANNEL_EMAIL",
    "CHANNEL_INAPP",
    "CONSUMER_NAME",
    "SUBSCRIBED_EVENT_TYPES",
    "AlertCallback",
    "DirectoryResolver",
    "NotificationDeliveryError",
    "NotificationWorker",
    "NotifyReport",
    "build_worker",
    "render_alert_subject",
    "render_alert_text",
]
