"""为 tasks 与 outbox_events 增加 trace_id

design §3.4.1 的事件信封有 trace_id 字段、§7.1 要求 trace_id 贯穿
「客户端请求 → M1 → M2 → 事件 → M3/M4 → M5 → 适配器 → CI」，
但 design §4.2 的基线表里这两张表都没有这一列 —— 补上。

Revision ID: 0002
Revises: 0c230b7658cd
Create Date: 2026-12-10
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0c230b7658cd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # outbox_events 是分区表：加列会级联到所有分区
    op.add_column(
        "outbox_events",
        sa.Column("trace_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "tasks",
        sa.Column("trace_id", sa.String(length=64), nullable=True),
    )
    op.create_index("ix_outbox_events_trace_id", "outbox_events", ["trace_id"])


def downgrade() -> None:
    op.drop_index("ix_outbox_events_trace_id", table_name="outbox_events")
    op.drop_column("tasks", "trace_id")
    op.drop_column("outbox_events", "trace_id")
