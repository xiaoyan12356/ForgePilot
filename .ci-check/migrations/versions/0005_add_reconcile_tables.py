"""新增 TAPD 状态对账的两张表：reconcile_runs / reconcile_conflicts

proposal AC-10 要求「按 2.3.7 映射表做**每日**对账」并「出具日报」，
且「冲突项 100% 告警」。日报要能被接口查询，就必须有地方落库 ——
design §4.2 未列这两张表，与 0002 补 trace_id 列、0003 补 processed_events
同性质（实现需要才补）。

两张表的分工：

- ``reconcile_runs`` —— 一次对账作业一行（每日定时 + 手动触发各一行）。
  记一致率、冲突数与作业状态，是「每日对账任务状态」的载体。
- ``reconcile_conflicts`` —— 一条冲突一行，挂在所属的 run 下。
  冲突项是**独立告警**的事件（不进一致率分母），明细必须留痕可追溯。

设计取舍：

- ``run_date`` 上建唯一索引，保证**同一天只留一次对账结果**（手动触发
  覆盖当天的定时结果，而不是堆出多行日报）。
- ``consistency_rate`` 用 ``numeric(6,5)`` 存比例（0~1），避免浮点误差；
  分母为 0 时存 NULL —— 「无样本」与「0% 一致」是两件事，不能混。
- 冲突明细不建外键级联删除：``reconcile_runs`` 只保留最近若干次，
  历史冲突明细仍要可查。

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-12
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "reconcile_runs",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("run_date", sa.Date(), nullable=False),
        sa.Column("trigger", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("consistent", sa.Integer(), nullable=False),
        sa.Column("conflicts", sa.Integer(), nullable=False),
        sa.Column("consistency_rate", sa.Numeric(precision=6, scale=5), nullable=True),
        sa.Column("written_back", sa.Integer(), nullable=False),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("detail", postgresql.JSONB(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("trigger IN ('scheduled','manual')", name="reconcile_runs_trigger"),
        sa.CheckConstraint(
            "status IN ('running','succeeded','failed','degraded')",
            name="reconcile_runs_status",
        ),
    )
    op.create_index(
        "uq_reconcile_runs_run_date",
        "reconcile_runs",
        ["run_date"],
        unique=True,
    )
    op.create_index(
        "ix_reconcile_runs_run_date_created",
        "reconcile_runs",
        ["run_date", "created_at"],
    )

    op.create_table(
        "reconcile_conflicts",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("run_id", sa.UUID(), nullable=False),
        sa.Column("ticket_no", sa.String(length=64), nullable=False),
        sa.Column("local_status", sa.String(length=32), nullable=False),
        sa.Column("tapd_status", sa.String(length=64), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("alerted", sa.Boolean(), nullable=False),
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
    )
    op.create_index(
        "ix_reconcile_conflicts_run_id",
        "reconcile_conflicts",
        ["run_id"],
    )
    op.create_index(
        "ix_reconcile_conflicts_ticket_no",
        "reconcile_conflicts",
        ["ticket_no"],
    )


def downgrade() -> None:
    op.drop_index("ix_reconcile_conflicts_ticket_no", table_name="reconcile_conflicts")
    op.drop_index("ix_reconcile_conflicts_run_id", table_name="reconcile_conflicts")
    op.drop_table("reconcile_conflicts")

    op.drop_index("ix_reconcile_runs_run_date_created", table_name="reconcile_runs")
    op.drop_index("uq_reconcile_runs_run_date", table_name="reconcile_runs")
    op.drop_table("reconcile_runs")
