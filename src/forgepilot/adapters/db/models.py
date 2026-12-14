"""ORM 模型：design §4.2 的全部实体。

要点：
- 所有时间列为 ``timestamptz``（UTC 存储），由 ``TimestampMixin`` 与显式的
  ``DateTime(timezone=True)`` 保证
- 枚举值以 ``CHECK`` 约束落在库里，而不是只靠应用层约定
  （design §4.6「区分枚举与实时」）
- ``outbox_events`` / ``audit_logs`` 为分区表；SQLAlchemy 不表达分区，
  由迁移用原生 DDL 建（见 ``migrations/``）
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from forgepilot.adapters.db.base import Base, TimestampMixin

# --------------------------------------------------------------------------
# design §4.6 状态枚举
# --------------------------------------------------------------------------
TICKET_STATUS = (
    "分析中",
    "待修复·待补充",
    "待修复·已就绪",
    "修复中",
    "待评审",
    "已完成",
    "失败",
)
TASK_STATUS = (
    "排队中",
    "准备环境",
    "执行中",
    "验证中",
    "已产出交付物",
    "已结束",
    "暂停中",
    "环境不可用",
    "失败",
    "已中止",
    "已熔断",
)
ROUND_STATE = ("running", "delivered", "failed", "aborted")
PR_STATE = ("open", "merged", "closed")
MERGE_STATE = ("NOT_STARTED", "MERGING", "MERGED", "MERGE_FAILED")
OPINION_STATUS = ("DRAFT", "PENDING_NEXT_ROUND", "ADDRESSED", "NOT_ADDRESSED")
VERIFICATION_OVERALL = ("PASS", "FAIL", "UNVERIFIABLE")
TRIAGE_STATE = ("pending", "ready", "need_info", "failed")
TRIAGE_FAILURE_KIND = ("system", "content")
OPINION_ANCHOR_TYPE = ("code_line", "screenshot", "test_report", "none")
#: 执行环境类型。**v1 只有本地执行设备**（决策 D16 / 红线 X14）：云端 VM 的创建、
#: 回收与池化编排推 v2，v1 一律不做 —— 所以枚举里没有 "vm"，
#: 数据库层直接挡住它，X14「出现 `type = vm` 的行即越界」这条判据因此**可机械检测**。
#: v2 引入云端 VM 时，需同时放宽本枚举与 ``ck_execution_envs_type`` 约束。
ENV_TYPE = ("local",)


def _in(column: str, values: tuple[str, ...]) -> str:
    """生成枚举 CHECK 约束表达式。"""
    rendered = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({rendered})"


class Principal(TimestampMixin, Base):
    """企业账号镜像（来自 SSO，只读同步，非本系统创建）。"""

    __tablename__ = "principals"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    external_id: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    groups: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    __table_args__ = (Index("ix_principals_active", "active"),)


class Ticket(TimestampMixin, Base):
    """工单投影 —— 工单状态机的唯一写入口所在（design §4.2.1）。"""

    __tablename__ = "tickets"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    ticket_no: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)
    module: Mapped[str] = mapped_column(String(256), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    status_reason: Mapped[str | None] = mapped_column(Text)
    tapd_status_raw: Mapped[str | None] = mapped_column(String(64))

    owner_principal_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("principals.id"), nullable=False
    )
    deputy_principal_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("principals.id"))
    module_owner_principal_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("principals.id"))

    target_repo: Mapped[str | None] = mapped_column(String(512))
    target_branch: Mapped[str | None] = mapped_column(String(256))
    base_commit: Mapped[str | None] = mapped_column(String(64))

    #: 本单绑定的必跑用例集（proposal A9：按模块映射、每单绑定、工单可覆盖）。
    #: 空列表表示「还没绑定」—— 首次验证时按模块映射写入。
    #: ``server_default`` 与迁移 0007 一致 —— ``alembic check`` 会比对两边的默认值。
    must_pass_case_ids: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )

    affected_version: Mapped[str | None] = mapped_column(String(256))
    expected_behavior: Mapped[str | None] = mapped_column(Text)
    reproduce_condition: Mapped[str | None] = mapped_column(Text)

    triage_state: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    triage_gaps: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    triage_failure_kind: Mapped[str | None] = mapped_column(String(16))

    current_round: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    auto_fix_eligible: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    external_closed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    external_merged: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    merged_pr_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("prs.id", use_alter=True, name="fk_tickets_merged_pr_id_prs")
    )
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)

    __table_args__ = (
        CheckConstraint(_in("status", TICKET_STATUS), name="status"),
        CheckConstraint(_in("triage_state", TRIAGE_STATE), name="triage_state"),
        CheckConstraint(
            _in("triage_failure_kind", (*TRIAGE_FAILURE_KIND, ""))
            + " OR triage_failure_kind IS NULL",
            name="triage_failure_kind",
        ),
        Index("ix_tickets_status_owner_updated", "status", "owner_principal_id", "updated_at"),
        Index(
            "ix_tickets_module_owner_pending_review",
            "module_owner_principal_id",
            postgresql_where="status = '待评审'",
        ),
        Index("ix_tickets_triage_gaps", "triage_gaps", postgresql_using="gin"),
    )


class TicketRound(TimestampMixin, Base):
    """轮次 —— 证据分区单位（design §4.2.2，INV-3 / INV-5）。"""

    __tablename__ = "ticket_rounds"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    ticket_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False
    )
    round_no: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    base_commit: Mapped[str | None] = mapped_column(String(64))
    head_commit: Mapped[str | None] = mapped_column(String(64))
    branch: Mapped[str | None] = mapped_column(String(256))
    pr_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("prs.id"))
    task_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tasks.id"))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    agent_summary: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("ticket_id", "round_no", name="uq_ticket_rounds_ticket_id_round_no"),
        CheckConstraint(_in("state", ROUND_STATE), name="state"),
        Index("ix_ticket_rounds_ticket_id_round_no", "ticket_id", "round_no"),
    )


class Task(TimestampMixin, Base):
    """任务 —— M4 的队列即此表（design §4.2.3，ADR-006）。"""

    __tablename__ = "tasks"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    ticket_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False
    )
    round_no: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    env_type: Mapped[str | None] = mapped_column(String(16))
    env_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("execution_envs.id"))
    priority: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_by: Mapped[str | None] = mapped_column(String(128))
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempt: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    timeout_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_detail: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    current_step: Mapped[str | None] = mapped_column(String(64))
    #: 全链路追踪 ID（design §7.1）
    trace_id: Mapped[str | None] = mapped_column(String(64))

    __table_args__ = (
        CheckConstraint(_in("status", TASK_STATUS), name="status"),
        CheckConstraint(_in("env_type", (*ENV_TYPE, "")) + " OR env_type IS NULL", name="env_type"),
        # 队列抢占：只扫「排队中」，按优先级与可用时间排序
        Index(
            "ix_tasks_queue",
            "status",
            "available_at",
            "priority",
            postgresql_where="status = '排队中'",
        ),
        # 工单级互斥：同一张单同时最多一个在途任务（design §4.4，EDGE-08）
        Index(
            "uq_tasks_active_ticket",
            "ticket_id",
            unique=True,
            postgresql_where="status IN ('执行中','排队中','准备环境','验证中')",
        ),
        Index("ix_tasks_locked_until", "locked_until", postgresql_where="locked_until IS NOT NULL"),
    )


class Opinion(TimestampMixin, Base):
    """意见（design §4.2.4，INV-4）。"""

    __tablename__ = "opinions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    ticket_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False
    )
    round_no: Mapped[int | None] = mapped_column(Integer)
    pr_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("prs.id"))
    author_principal_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("principals.id"), nullable=False
    )
    body: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    anchor_type: Mapped[str | None] = mapped_column(String(32))
    anchor: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    addressed_round: Mapped[int | None] = mapped_column(Integer)
    addressed_by_heuristic: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    __table_args__ = (
        CheckConstraint(_in("status", OPINION_STATUS), name="status"),
        CheckConstraint(
            _in("anchor_type", (*OPINION_ANCHOR_TYPE, "")) + " OR anchor_type IS NULL",
            name="anchor_type",
        ),
        Index("ix_opinions_ticket_id_status", "ticket_id", "status"),
    )


class VerificationResult(TimestampMixin, Base):
    """验证结论 —— 合入闸门的唯一依据（design §4.2.5，2.3.4）。"""

    __tablename__ = "verification_results"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    ticket_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False
    )
    round_no: Mapped[int] = mapped_column(Integer, nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    overall: Mapped[str] = mapped_column(String(16), nullable=False)
    must_pass: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    regression: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, nullable=False)
    uncovered: Mapped[list[Any]] = mapped_column(JSONB, default=list, nullable=False)
    run_ids: Mapped[list[str]] = mapped_column(JSONB, default=list, nullable=False)
    source: Mapped[str] = mapped_column(String(32), default="forgepilot", nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "ticket_id", "round_no", name="uq_verification_results_ticket_id_round_no"
        ),
        CheckConstraint(_in("overall", VERIFICATION_OVERALL), name="overall"),
    )


class EvidencePackage(TimestampMixin, Base):
    """证据包 —— 不可变快照（design §4.2.6，INV-5）。"""

    __tablename__ = "evidence_packages"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    ticket_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False
    )
    round_no: Mapped[int] = mapped_column(Integer, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    object_prefix: Mapped[str | None] = mapped_column(String(512))
    immutable: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    __table_args__ = (
        UniqueConstraint("ticket_id", "round_no", name="uq_evidence_packages_ticket_id_round_no"),
        CheckConstraint("immutable", name="immutable"),
    )


class Pr(TimestampMixin, Base):
    """PR（design §4.2.7）。"""

    __tablename__ = "prs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    ticket_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False
    )
    round_no: Mapped[int | None] = mapped_column(Integer)
    pr_no: Mapped[str] = mapped_column(String(64), nullable=False)
    repo: Mapped[str] = mapped_column(String(512), nullable=False)
    branch: Mapped[str] = mapped_column(String(256), nullable=False)
    base_commit: Mapped[str | None] = mapped_column(String(64))
    head_commit: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    merge_state: Mapped[str] = mapped_column(String(16), default="NOT_STARTED", nullable=False)
    merged_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("principals.id"))
    merged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    external_merge: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    merge_error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    __table_args__ = (
        UniqueConstraint("repo", "pr_no", name="uq_prs_repo_pr_no"),
        CheckConstraint(_in("state", PR_STATE), name="state"),
        CheckConstraint(_in("merge_state", MERGE_STATE), name="merge_state"),
        Index("ix_prs_ticket_id_round_no", "ticket_id", "round_no"),
    )


class IdempotencyKey(Base):
    """幂等键登记（design §4.2.8，ADR-012）。"""

    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(String(256), primary_key=True)
    endpoint: Mapped[str] = mapped_column(String(512), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[uuid.UUID | None] = mapped_column()
    response_snapshot: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class OutboxEvent(Base):
    """领域事件 outbox —— 按 ``created_at`` 月度分区（design §4.2.9 / §4.4，ADR-005）。

    PostgreSQL 要求分区表的唯一/主键约束必须包含全部分区键，因此主键是
    ``(id, created_at)``、唯一约束是 ``(event_id, created_at)``，而非 design §4.2.9
    表格里单列的 ``id`` / ``event_id``。event_id 的全局唯一由生产端 uuid4 与
    消费端去重表共同保证（Task 10）。
    """

    __tablename__ = "outbox_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    type: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    aggregate_type: Mapped[str] = mapped_column(String(64), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), primary_key=True, nullable=False
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    #: 全链路追踪 ID（design §3.4.1 事件信封 / §7.1）
    trace_id: Mapped[str | None] = mapped_column(String(64))

    __table_args__ = (
        UniqueConstraint("event_id", "created_at", name="uq_outbox_events_event_id_created_at"),
        Index(
            "ix_outbox_events_unpublished",
            "created_at",
            postgresql_where="published_at IS NULL",
        ),
        Index("ix_outbox_events_trace_id", "trace_id"),
        # 工单事件流（GET /tickets/{id}/events）按 aggregate_id 取并按时间排序
        Index("ix_outbox_events_aggregate", "aggregate_id", "created_at"),
    )


class ProcessedEvent(Base):
    """消费端去重记录（design §1.3.3「消费端幂等」/ Task 11）。

    去重键是 **(消费者, event_id)** 而不是单独的 event_id —— 同一个事件可以被
    多个消费者各处理一次，但同一个消费者对同一个事件只产生一次副作用。

    这张表**不分区**：它只保留 7 天，由投递 worker 定期清理。
    """

    __tablename__ = "processed_events"

    consumer: Mapped[str] = mapped_column(String(128), primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (Index("ix_processed_events_processed_at", "processed_at"),)


class ExecutionEnv(TimestampMixin, Base):
    """执行环境注册表（design §4.2.10）。"""

    __tablename__ = "execution_envs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    capacity: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    current_load: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_heartbeat: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("type", "name", name="uq_execution_envs_type_name"),
        CheckConstraint(_in("type", ENV_TYPE), name="type"),
        Index("ix_execution_envs_type_status", "type", "status"),
    )


class AuditLog(Base):
    """写操作审计（design §5.5）—— 按 ``created_at`` 月度分区。

    与 OutboxEvent 同理，分区表的主键必须是 ``(id, created_at)``。
    """

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    principal_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("principals.id"))
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(String(64))
    request_id: Mapped[str | None] = mapped_column(String(64))
    trace_id: Mapped[str | None] = mapped_column(String(64))
    result: Mapped[str] = mapped_column(String(16), nullable=False)
    detail: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), primary_key=True, nullable=False
    )

    __table_args__ = (
        Index(
            "ix_audit_logs_resource",
            "resource_type",
            "resource_id",
            "created_at",
        ),
    )


class AgentSession(TimestampMixin, Base):
    """M9 的会话（design §3.3 对话接口）。

    design §4.2 的表清单里**没有**会话表 —— 但「跨会话定位」（§1.4.5）要求
    会话历史能跨请求读��，否则定位只能看见当前这一轮的话。
    与 0002 补 trace_id、0003 补 processed_events、0007 补 must_pass_case_ids
    同性质（实现需要才补），记为偏差 D-28。

    消息正文以 JSONB 数组存 —— v1 的会话是「一轮对话」，不需要独立的消息表。
    """

    __tablename__ = "agent_sessions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    principal_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("principals.id"), nullable=False)
    #: 建会话时携带的上下文工单 id。``server_default`` 与迁移 0008 一致 ——
    #: ``alembic check`` 会比对两边的默认值。
    context_ticket_ids: Mapped[list[str]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )
    #: 对话消息（``[{id, role, body, created_at}]``）
    messages: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, default=list, server_default=text("'[]'::jsonb"), nullable=False
    )

    __table_args__ = (Index("ix_agent_sessions_principal_created", "principal_id", "created_at"),)


class NotificationDelivery(TimestampMixin, Base):
    """通知投递记录（design §4.2.10，M8）。

    这张表记的是**投递台账**：某个事件经某个通道投给某个收件人的结果。
    唯一约束 ``(event_id, channel, recipient)`` 是投递幂等的依据 ——
    同一事件不会经同一通道给同一收件人投递两次。

    站内消息**本体**在 :class:`Notification` 表；两者分开是因为「消息已生成」
    与「消息已投到某个通道」是两件事，失败重投时只重投后者。
    """

    __tablename__ = "notification_deliveries"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    event_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    recipient: Mapped[str] = mapped_column(String(256), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint(
            "event_id", "channel", "recipient", name="uq_notification_deliveries_event_channel"
        ),
        Index("ix_notification_deliveries_state", "state"),
    )


class Notification(TimestampMixin, Base):
    """站内消息（M8，design §3.3 的 ``GET /notifications``）。

    **只放用户可见的文案** —— 正文在写入前已按 design §8.5 脱敏，
    不含仓库名 / 分支名 / 内部服务名。内部诊断信息（错误码、trace_id、
    告警级别）放在 ``meta`` 里，接口层只对有权限的人返回。

    与 :class:`NotificationDelivery` 的分工：这张表是**消息本体**
    （一条消息一行），那张表是**投递台账**（一个事件 × 一个通道 × 一个收件人一行）。
    """

    __tablename__ = "notifications"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    #: 来源事件（幂等的锚点）
    event_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    #: 事件类型
    event_type: Mapped[str] = mapped_column(String(128), nullable=False)
    #: 收件人
    principal_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    #: 关联工单
    ticket_id: Mapped[uuid.UUID | None] = mapped_column()
    ticket_no: Mapped[str | None] = mapped_column(String(64))
    #: 标题（用户可见）
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    #: 正文（用户可见，已脱敏）
    body: Mapped[str] = mapped_column(Text, nullable=False)
    #: 告警级别（P0~P3）
    level: Mapped[str] = mapped_column(String(8), default="P3", nullable=False)
    #: 错误码
    error_code: Mapped[str | None] = mapped_column(String(64))
    #: 全链路追踪 ID
    trace_id: Mapped[str | None] = mapped_column(String(64))
    #: 建议动作链接
    action_url: Mapped[str | None] = mapped_column(String(512))
    #: 是否已读
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: 附加信息（未读数、缺失项清单等）
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)

    __table_args__ = (
        # 同一事件对同一收件人只生成一条站内消息
        UniqueConstraint("event_id", "principal_id", name="uq_notifications_event_id_principal_id"),
        Index("ix_notifications_principal_read", "principal_id", "read_at"),
        Index("ix_notifications_principal_created", "principal_id", "created_at"),
    )


class ExperienceEntry(TimestampMixin, Base):
    """RSI 经验条目（design §4.2.10，M10）—— 只入库 + 人工采纳，不自动生效（X10）。"""

    __tablename__ = "experience_entries"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    scope: Mapped[str] = mapped_column(String(128), nullable=False)
    pattern: Mapped[str] = mapped_column(Text, nullable=False)
    source_ticket_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tickets.id"))
    source_round: Mapped[int | None] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    adopted_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("principals.id"))
    adopted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    injected_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    __table_args__ = (
        CheckConstraint(_in("state", ("pending_adopt", "adopted", "rejected")), name="state"),
        Index("ix_experience_entries_state_scope", "state", "scope"),
    )


# --------------------------------------------------------------------------
# TAPD 状态对账（proposal AC-10 / design §7.4「状态对账」门禁）
# --------------------------------------------------------------------------
#: 对账作业的触发方式：定时（每日）或手动。
RECONCILE_TRIGGER_SCHEDULED = "scheduled"
RECONCILE_TRIGGER_MANUAL = "manual"
RECONCILE_TRIGGERS = (RECONCILE_TRIGGER_SCHEDULED, RECONCILE_TRIGGER_MANUAL)

#: 对账作业的状态。
RECONCILE_STATUS_RUNNING = "running"
RECONCILE_STATUS_SUCCEEDED = "succeeded"
RECONCILE_STATUS_FAILED = "failed"
RECONCILE_STATUS_DEGRADED = "degraded"
RECONCILE_STATUSES = (
    RECONCILE_STATUS_RUNNING,
    RECONCILE_STATUS_SUCCEEDED,
    RECONCILE_STATUS_FAILED,
    RECONCILE_STATUS_DEGRADED,
)


class ReconcileRun(TimestampMixin, Base):
    """一次 TAPD 状态对账作业 —— 「每日对账任务状态」的载体。

    ``run_date`` 上有唯一索引：同一天只留一份对账结果（手动触发覆盖当天的
    定时结果），日报因此永远只有一份，不会随重复触发堆出多行。
    """

    __tablename__ = "reconcile_runs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    #: 对账日（UTC 日期）
    run_date: Mapped[date] = mapped_column(Date, nullable=False)
    #: ``scheduled``（每日定时）/ ``manual``（手动触发）
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)
    #: 作业状态（见 :data:`RECONCILE_STATUSES`）
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    #: 参与比对的工单数（**不含**冲突项 —— 冲突项不计入一致率分母）
    total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    #: 一致的工单数
    consistent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    #: 冲突项数
    conflicts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    #: 一致率（0~1）。分母为 0 时为 NULL ——「无样本」与「0% 一致」不是一回事。
    consistency_rate: Mapped[float | None] = mapped_column(Numeric(6, 5))
    #: 本次回写到 TAPD 的工单数
    written_back: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    #: 失败项数
    failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    #: 附加信息（失败原因摘要、降级原因）
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint(_in("trigger", RECONCILE_TRIGGERS), name="reconcile_runs_trigger"),
        CheckConstraint(_in("status", RECONCILE_STATUSES), name="reconcile_runs_status"),
        # 同一天只留一次对账结果 —— 用唯一**索引**而不是唯一约束：
        # 索引能覆盖「按日期取最近一次」这个查询，约束不能
        Index("uq_reconcile_runs_run_date", "run_date", unique=True),
        Index("ix_reconcile_runs_run_date_created", "run_date", "created_at"),
    )


class ReconcileConflict(TimestampMixin, Base):
    """一条对账冲突。

    冲突项**独立告警**（proposal AC-10）且**不计入一致率分母** —— 因此
    明细必须单独留痕：日报要给出冲突数与冲突明细。
    """

    __tablename__ = "reconcile_conflicts"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    #: 所属的对账作业（**不建外键**：run 只保留最近若干次，历史明细仍要可查）
    run_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    ticket_no: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 本地当前状态
    local_status: Mapped[str] = mapped_column(String(32), nullable=False)
    #: TAPD 侧原始状态
    tapd_status: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 冲突类别（见 domain 层的冲突种类常量）
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    #: 冲突原因（人可读）
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    #: 是否已产生告警 —— AC-10 要求冲突项 100% 告警，这个标记是「100%」的可核对凭据
    alerted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    __table_args__ = (
        Index("ix_reconcile_conflicts_run_id", "run_id"),
        Index("ix_reconcile_conflicts_ticket_no", "ticket_no"),
    )
