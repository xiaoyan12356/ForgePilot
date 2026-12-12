"""新增站内消息表 notifications

M8（通知）需要一个「消息本体」的存储：design §4.2.10 只列了
``notification_deliveries``（投递台账），而 ``GET /notifications``
要返回**站内消息列表与未读数** —— 台账里只有 (事件, 通道, 收件人, 状态)，
既没有文案也没有「已读」标记，撑不起这个接口。

因此补一张 ``notifications`` 表，与 ``notification_deliveries`` 分工：

- ``notifications`` —— 消息本体，一条消息一行（用户可见文案 + 已读标记）
- ``notification_deliveries`` —— 投递台账，一个事件 × 通道 × 收件人一行

唯一约束 ``(event_id, principal_id)`` 保证同一事件对同一收件人只生成一条
站内消息 —— 与 outbox 的消费端幂等（Task 11）一起构成双保险。

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "notifications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=128), nullable=False),
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column("ticket_id", sa.Uuid(), nullable=True),
        sa.Column("ticket_no", sa.String(length=64), nullable=True),
        sa.Column("title", sa.String(length=256), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("level", sa.String(length=8), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("trace_id", sa.String(length=64), nullable=True),
        sa.Column("action_url", sa.String(length=512), nullable=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("meta", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "event_id",
            "principal_id",
            name="uq_notifications_event_id_principal_id",
        ),
    )
    op.create_index(
        "ix_notifications_principal_read",
        "notifications",
        ["principal_id", "read_at"],
    )
    op.create_index(
        "ix_notifications_principal_created",
        "notifications",
        ["principal_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_notifications_principal_created", table_name="notifications")
    op.drop_index("ix_notifications_principal_read", table_name="notifications")
    op.drop_table("notifications")
