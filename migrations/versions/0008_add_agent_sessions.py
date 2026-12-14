"""新增 agent_sessions 表（M9 的会话）

design §3.3 的对话接口要求「新建会话 / 会话列表 / 会话详情 / 发消息」，
而 §1.4.5 的**跨会话定位**要求会话历史能跨请求读到 —— 没有落库就做不到
（只能看见当前这一轮的话）。design §4.2 的表清单里没有会话表，与 0002 补
trace_id 列、0003 补 processed_events 表、0007 补 must_pass_case_ids 列
同性质（实现需要才补），记为偏差 D-28。

消息正文以 JSONB 数组存：v1 的会话就是「一轮对话」，不需要独立的消息表。

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "agent_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column(
            "context_ticket_ids",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "messages",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["principal_id"], ["principals.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_agent_sessions_principal_created",
        "agent_sessions",
        ["principal_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_agent_sessions_principal_created", table_name="agent_sessions")
    op.drop_table("agent_sessions")
