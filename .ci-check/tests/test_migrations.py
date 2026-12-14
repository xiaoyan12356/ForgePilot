"""Task 2 验收：迁移基线、表结构、索引与分区。

对应 tasks-v1.md「Task 2: 创建数据库 schema 与迁移基线」的七条验收标准。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from forgepilot.adapters.db import Base
from tests.fixtures.db import run_migrations

# design §4.2 的 14 张业务表 + Alembic 版本表
# processed_events 是 Task 11 补的消费端去重表 —— design §4.2 未列，
# 与 0002 补 trace_id 列同性质（实现需要才补）
# reconcile_runs / reconcile_conflicts 是 Task 36 补的对账结果表 ——
# AC-10 要求「每日对账出具日报」且日报可经接口查询，必须有地方落库
# notifications 是 Task 33 补的站内消息表 —— design §4.2 只列了
# notification_deliveries（投递台账），而「GET /notifications 返回列表与未读数」
# 需要消息本体与已读标记，撑不起那个接口
# agent_sessions 是 Task 31 补的 M9 会话表（偏差 D-28）——
# design §3.3 要求会话可跨请求读取，跨会话定位才有来源
EXPECTED_TABLES = {
    "alembic_version",
    "agent_sessions",
    "audit_logs",
    "evidence_packages",
    "execution_envs",
    "experience_entries",
    "idempotency_keys",
    "notification_deliveries",
    "notifications",
    "opinions",
    "outbox_events",
    "principals",
    "processed_events",
    "prs",
    "reconcile_conflicts",
    "reconcile_runs",
    "tasks",
    "ticket_rounds",
    "tickets",
    "verification_results",
}

# design §4.4 列出的索引 → (表, 期望覆盖的列, 期望出现在谓词里的取值)
REQUIRED_INDEXES = {
    ("tickets", "uq_tickets_ticket_no"): (["ticket_no"], None),
    ("tickets", "ix_tickets_status_owner_updated"): (
        ["status", "owner_principal_id", "updated_at"],
        None,
    ),
    ("tickets", "ix_tickets_module_owner_pending_review"): (
        ["module_owner_principal_id"],
        "待评审",
    ),
    ("tickets", "ix_tickets_triage_gaps"): (["triage_gaps"], None),
    ("ticket_rounds", "uq_ticket_rounds_ticket_id_round_no"): (
        ["ticket_id", "round_no"],
        None,
    ),
    ("tasks", "uq_tasks_active_ticket"): (["ticket_id"], "执行中"),
    ("tasks", "ix_tasks_queue"): (["status", "available_at", "priority"], "排队中"),
    ("tasks", "ix_tasks_locked_until"): (["locked_until"], "locked_until IS NOT NULL"),
    ("opinions", "ix_opinions_ticket_id_status"): (["ticket_id", "status"], None),
    ("verification_results", "uq_verification_results_ticket_id_round_no"): (
        ["ticket_id", "round_no"],
        None,
    ),
    ("evidence_packages", "uq_evidence_packages_ticket_id_round_no"): (
        ["ticket_id", "round_no"],
        None,
    ),
    ("outbox_events", "uq_outbox_events_event_id_created_at"): (
        ["event_id", "created_at"],
        None,
    ),
    ("outbox_events", "ix_outbox_events_unpublished"): (
        ["created_at"],
        "published_at IS NULL",
    ),
    ("audit_logs", "ix_audit_logs_resource"): (
        ["resource_type", "resource_id", "created_at"],
        None,
    ),
}

PARTITIONED_TABLES = ("outbox_events", "audit_logs")


async def fetch_all(
    connection: AsyncConnection, sql: str, **params: object
) -> list[dict[str, Any]]:
    result = await connection.execute(text(sql), params)
    return [dict(row) for row in result.mappings().all()]


def fetch_all_sync(url: str, sql: str, **params: object) -> list[dict[str, Any]]:
    """同步取数：会话级夹具是同步的，不能在已有事件循环里 asyncio.run。"""

    async def _inner() -> list[dict[str, Any]]:
        engine = create_async_engine(url)
        try:
            async with engine.connect() as connection:
                result = await connection.execute(text(sql), params)
                return [dict(row) for row in result.mappings().all()]
        finally:
            await engine.dispose()

    return asyncio.run(_inner())


# ---------------------------------------------------------------------------
# 验收标准 1：空库执行全部迁移后，design §4.2 的表全部存在
# ---------------------------------------------------------------------------
async def test_all_expected_tables_exist(db_connection: AsyncConnection) -> None:
    rows = await fetch_all(
        db_connection,
        "select table_name from information_schema.tables where table_schema = 'public'",
    )
    present = {row["table_name"] for row in rows}
    missing = EXPECTED_TABLES - present
    assert not missing, f"迁移后缺少表：{sorted(missing)}"


async def test_model_table_set_matches_database(db_connection: AsyncConnection) -> None:
    """ORM 模型声明的表与库里的表必须一一对应，防止模型漂移。

    分区子表由父表隐式管理、不在模型里，比对时排除。
    """
    rows = await fetch_all(
        db_connection,
        """
        select c.relname as name, (inh.inhrelid is not null) as is_partition_child
        from pg_class c
        join pg_namespace n on n.oid = c.relnamespace
        left join pg_inherits inh on inh.inhrelid = c.oid
        where n.nspname = 'public' and c.relkind in ('r', 'p')
        """,
    )
    plain = {
        row["name"]
        for row in rows
        if not row["is_partition_child"] and row["name"] != "alembic_version"
    }
    assert plain == set(Base.metadata.tables), (
        f"模型与库不一致；库多出 {sorted(plain - set(Base.metadata.tables))}，"
        f"库缺少 {sorted(set(Base.metadata.tables) - plain)}"
    )


# ---------------------------------------------------------------------------
# 验收标准 2：迁移连续执行两次无报错、无重复对象
# ---------------------------------------------------------------------------
def test_migrations_are_idempotent(migrated_database: str) -> None:
    """迁移是同步用例：Alembic 内部用 asyncio.run，不能在事件循环里调用。"""
    sql = "select table_name from information_schema.tables where table_schema = 'public'"
    before = {row["table_name"] for row in fetch_all_sync(migrated_database, sql)}
    run_migrations(migrated_database)
    run_migrations(migrated_database)
    after = {row["table_name"] for row in fetch_all_sync(migrated_database, sql)}
    assert before == after, "重复执行迁移后表集合发生变化"


# ---------------------------------------------------------------------------
# 验收标准 3：design §4.4 列出的索引全部存在
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("target", list(REQUIRED_INDEXES))
async def test_required_index_exists(
    db_connection: AsyncConnection, target: tuple[str, str]
) -> None:
    table, index_name = target
    expected_columns, expected_predicate = REQUIRED_INDEXES[target]
    rows = await fetch_all(
        db_connection,
        """
        select indexname, indexdef
        from pg_indexes
        where schemaname = 'public' and tablename = :table and indexname = :index_name
        """,
        table=table,
        index_name=index_name,
    )
    assert rows, f"缺少索引 {table}.{index_name}"
    definition = str(rows[0]["indexdef"])
    for column in expected_columns:
        assert column in definition, f"{table}.{index_name} 未覆盖列 {column}：{definition}"
    if expected_predicate is not None:
        # PG 会把谓词改写成带类型转换的形式（如 status::text = '待评审'::text），
        # 因此只比对关键取值，不比对整段文本
        assert expected_predicate in definition, (
            f"{table}.{index_name} 谓词不含 {expected_predicate}：{definition}"
        )


async def test_partial_unique_index_is_unique_and_predicated(
    db_connection: AsyncConnection,
) -> None:
    """工单级互斥索引必须是唯一索引且带部分谓词（design §4.4 / EDGE-08）。"""
    rows = await fetch_all(
        db_connection,
        """
        select i.indisunique, i.indpred is not null as has_predicate,
               pg_get_expr(i.indpred, i.indrelid) as predicate
        from pg_index i
        join pg_class c on c.oid = i.indexrelid
        where c.relname = 'uq_tasks_active_ticket'
        """,
    )
    assert rows, "缺少 uq_tasks_active_ticket"
    row = rows[0]
    assert row["indisunique"] is True, "工单级互斥索引必须是唯一索引"
    assert row["has_predicate"] is True, "工单级互斥索引必须是部分索引"
    assert "执行中" in str(row["predicate"])


# ---------------------------------------------------------------------------
# 验收标准 4：工单级互斥在数据层真实生效
# ---------------------------------------------------------------------------
async def test_one_active_task_per_ticket(db_connection: AsyncConnection) -> None:
    principal_id = uuid.uuid4()
    ticket_id = uuid.uuid4()
    await db_connection.execute(
        text(
            "insert into principals (id, external_id, name, groups, active) "
            "values (:id, :external_id, :name, '[]'::jsonb, true)"
        ),
        {"id": principal_id, "external_id": f"ext-{principal_id}", "name": "测试用户"},
    )
    await db_connection.execute(
        text(
            "insert into tickets (id, ticket_no, title, module, status, owner_principal_id, "
            "triage_state, triage_gaps, current_round, auto_fix_eligible, external_closed, "
            "external_merged, version) "
            "values (:id, :ticket_no, '标题', '模块', '修复中', :owner, 'pending', '[]'::jsonb, "
            "0, false, false, false, 1)"
        ),
        {"id": ticket_id, "ticket_no": f"FP-{ticket_id.hex[:6]}", "owner": principal_id},
    )
    await db_connection.execute(
        text(
            "insert into tasks (id, ticket_id, round_no, status, priority, attempt, "
            "created_at, updated_at) values (:id, :ticket_id, 1, '执行中', 0, 0, now(), now())"
        ),
        {"id": uuid.uuid4(), "ticket_id": ticket_id},
    )
    with pytest.raises(Exception):  # noqa: B017, PT011
        await db_connection.execute(
            text(
                "insert into tasks (id, ticket_id, round_no, status, priority, attempt, "
                "created_at, updated_at) "
                "values (:id, :ticket_id, 2, '验证中', 0, 0, now(), now())"
            ),
            {"id": uuid.uuid4(), "ticket_id": ticket_id},
        )


# ---------------------------------------------------------------------------
# 验收标准 5：outbox_events 与 audit_logs 按 created_at 月度分区
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("table", PARTITIONED_TABLES)
async def test_table_is_partitioned_by_created_at(
    db_connection: AsyncConnection, table: str
) -> None:
    rows = await fetch_all(
        db_connection,
        """
        select c.relkind::text as relkind, pg_get_partkeydef(c.oid) as partition_key
        from pg_class c
        join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = 'public' and c.relname = :table
        """,
        table=table,
    )
    assert rows, f"缺少表 {table}"
    assert rows[0]["relkind"] == "p", f"{table} 不是分区表"
    assert "created_at" in str(rows[0]["partition_key"]), f"{table} 未按 created_at 分区"


@pytest.mark.parametrize("table", PARTITIONED_TABLES)
async def test_monthly_and_default_partitions_exist(
    db_connection: AsyncConnection, table: str
) -> None:
    rows = await fetch_all(
        db_connection,
        """
        select child.relname as name, pg_get_expr(child.relpartbound, child.oid) as bound
        from pg_class child
        join pg_inherits inh on inh.inhrelid = child.oid
        join pg_class parent on parent.oid = inh.inhparent
        join pg_namespace ns on ns.oid = child.relnamespace
        where ns.nspname = 'public' and parent.relname = :table
        """,
        table=table,
    )
    bounds = [str(row["bound"]) for row in rows]
    monthly = [b for b in bounds if "FOR VALUES FROM" in b]
    assert len(monthly) >= 4, f"{table} 的月度分区不足：{bounds}"
    assert any(b == "DEFAULT" for b in bounds), f"{table} 缺少默认分区兜底：{bounds}"


async def test_ensure_month_partition_function_is_available(
    db_connection: AsyncConnection,
) -> None:
    rows = await fetch_all(
        db_connection,
        """
        select p.proname
        from pg_proc p
        join pg_namespace n on n.oid = p.pronamespace
        where n.nspname = 'public' and p.proname = 'ensure_month_partition'
        """,
    )
    assert rows, "缺少 public.ensure_month_partition 月度分区维护函数"


async def test_ensure_month_partition_creates_new_month(
    db_connection: AsyncConnection,
) -> None:
    """分区维护函数必须能真的建出新区间（design §4.4 的月度分区要求）。"""
    await db_connection.execute(
        text(
            "select public.ensure_month_partition("
            "'outbox_events', date_trunc('month', now() + interval '6 month')::date)"
        )
    )
    expected = await fetch_all(
        db_connection,
        "select to_char(date_trunc('month', now() + interval '6 month'), 'YYYYMM') as suffix",
    )
    rows = await fetch_all(
        db_connection,
        """
        select child.relname as name
        from pg_class child
        join pg_inherits inh on inh.inhrelid = child.oid
        join pg_class parent on parent.oid = inh.inhparent
        where parent.relname = 'outbox_events'
        """,
    )
    names = {row["name"] for row in rows}
    target = f"outbox_events_{expected[0]['suffix']}"
    assert target in names, f"未建出 6 个月后的分区 {target}：{sorted(names)}"


# ---------------------------------------------------------------------------
# 验收标准 6：所有时间列为 timestamptz
# ---------------------------------------------------------------------------
async def test_all_time_columns_are_timestamptz(db_connection: AsyncConnection) -> None:
    rows = await fetch_all(
        db_connection,
        r"""
        select table_name, column_name, data_type
        from information_schema.columns
        where table_schema = 'public'
          and (
                column_name like '%\_at'
                or column_name like 'started\_%'
                or column_name like 'ended\_%'
              )
          and table_name not like '%\_default'
          and table_name not like '%\_2026%'
          and table_name not like '%\_2027%'
        """,
    )
    assert rows, "未找到任何时间列，验收无效"
    wrong = [
        f"{row['table_name']}.{row['column_name']}({row['data_type']})"
        for row in rows
        if row["data_type"] != "timestamp with time zone"
    ]
    assert not wrong, f"以下时间列不是 timestamptz：{wrong}"


async def test_timestamps_store_utc_instant(db_connection: AsyncConnection) -> None:
    """timestamptz 存的是绝对时刻：写入 +08 的 08:00，读回的 UTC 值必须是 00:00。"""
    external_id = f"tz-{uuid.uuid4().hex[:8]}"
    await db_connection.execute(
        text(
            "insert into principals (id, external_id, name, groups, active, created_at) "
            "values (:id, :external_id, '时区', '[]'::jsonb, true, "
            "TIMESTAMPTZ '2026-12-10 08:00:00+08')"
        ),
        {"id": uuid.uuid4(), "external_id": external_id},
    )
    rows = await fetch_all(
        db_connection,
        "select created_at at time zone 'UTC' as utc_value from principals "
        "where external_id = :external_id",
        external_id=external_id,
    )
    assert len(rows) == 1
    assert rows[0]["utc_value"] == datetime(2026, 12, 10, 0, 0)


# ---------------------------------------------------------------------------
# 红线 X14：v1 不提供云端 VM —— 数据库层直接挡住
# ---------------------------------------------------------------------------
async def test_execution_env_rejects_vm_type(db_connection: AsyncConnection) -> None:
    """红线 X14 的判据「``execution_envs`` 出现 ``type = vm`` 的行即越界」。

    判据要在**数据层**成立，才谈得上"可机械检测" —— 只靠应用层不写这段代码，
    是靠人记得，不是靠系统挡。
    """
    with pytest.raises(Exception):  # noqa: B017, PT011
        await db_connection.execute(
            text(
                "insert into execution_envs (id, type, name, status, capacity, "
                "current_load, created_at, updated_at) "
                "values (:id, 'vm', '云端实例', 'available', 1, 0, now(), now())"
            ),
            {"id": uuid.uuid4()},
        )


async def test_execution_env_accepts_local_type(db_connection: AsyncConnection) -> None:
    """对照组：合法的 ``local`` 必须能写进去 —— 否则上一条只是约束写坏了。"""
    name = f"local-{uuid.uuid4().hex[:8]}"
    await db_connection.execute(
        text(
            "insert into execution_envs (id, type, name, status, capacity, "
            "current_load, created_at, updated_at) "
            "values (:id, 'local', :name, 'available', 1, 0, now(), now())"
        ),
        {"id": uuid.uuid4(), "name": name},
    )
    rows = await fetch_all(
        db_connection,
        "select type from execution_envs where name = :name",
        name=name,
    )
    assert len(rows) == 1
    assert rows[0]["type"] == "local"
