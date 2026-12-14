"""为 outbox_events 增加 (aggregate_id, created_at) 索引

design §3.3 的 ``GET /tickets/{id}/events`` 要按工单取事件流并按时间排序，
而 outbox_events 是分区表 —— 没有这个索引就只能逐分区扫，工单详情页的
读取会随事件总量线性变慢。

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 分区表上的索引建在父表上，PostgreSQL 会自动传播到所有分区
    op.create_index(
        "ix_outbox_events_aggregate",
        "outbox_events",
        ["aggregate_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_outbox_events_aggregate", table_name="outbox_events")
