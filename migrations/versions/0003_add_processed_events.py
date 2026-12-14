"""新增消费端去重表 processed_events

design §1.3.3「事件机制」要求消费端幂等：同一 event_id 被投递多次时，
消费端只产生一次副作用。实现方式是 (consumer, event_id) 复合主键 ——
同一个事件可以被多个消费者各处理一次，但同一消费者只处理一次。

去重记录与消费方的副作用写在同一个事务里：消费失败则整笔回滚，事件可重投；
消费成功则去重记录与副作用一起提交。

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "processed_events",
        sa.Column("consumer", sa.String(length=128), nullable=False),
        sa.Column("event_id", sa.UUID(), nullable=False),
        sa.Column(
            "processed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("consumer", "event_id"),
    )
    op.create_index(
        "ix_processed_events_processed_at",
        "processed_events",
        ["processed_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_processed_events_processed_at", table_name="processed_events")
    op.drop_table("processed_events")
