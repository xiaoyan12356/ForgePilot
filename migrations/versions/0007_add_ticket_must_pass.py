"""给 tickets 补 must_pass_case_ids 列（每单绑定的必跑用例集）

proposal A9：「``must_pass`` 用例集由**每单绑定**（随工单存储，变更需走评审），
按工单所属模块映射到一组固定用例；工单可覆盖」。design §4.2.1 的 ``tickets``
列定义里没有这一列 —— 与 0002 补 trace_id 列、0003 补 processed_events 表
同性质（实现需要才补）。

设计取舍：

- 用 ``JSONB`` 存字符串数组：用例集本身是「一组固定用例」的 id，形状简单，
  不需要独立成表（它们不是实体，只是 id 的集合）。
- ``server_default = '[]'::jsonb`` 且**非空**：没有绑定与「绑定了空集合」是两件事
  —— 前者表示「还没绑定，首次验证时按模块映射写入」，后者表示「这张单明确
  一个必跑用例都没有」，后者不该被悄悄填上。

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tickets",
        sa.Column(
            "must_pass_case_ids",
            postgresql.JSONB(),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("tickets", "must_pass_case_ids")
