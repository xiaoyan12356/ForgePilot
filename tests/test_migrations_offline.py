"""Task 2 验收（**离线**部分）：不连数据库也能验的迁移产物。

对应 tasks-v1.md「Task 2: 创建数据库 schema 与迁移基线」中不依赖活库的判据。
为什么要有这一层：迁移链是全项目最广的下游（8 个任务依赖它），而 CI 的
数据库服务并非每个 job 都有 —— 把"迁移产物长什么样"这一层拆出来单独断言，
**没有数据库也能拦住 schema 漂移**。

需要活库的部分在 ``tests/test_migrations.py``（空库实跑、幂等、数据层生效）。
"""

from __future__ import annotations

import io
import re
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parents[1]

#: 迁移链必须产出的表。
#:
#: - design §4.2 列的 14 张业务表
#: - ``alembic_version``：Alembic 版本表
#: - ``processed_events``：消费端去重表（偏差 D-9）
#: - ``notifications``：站内消息表（Task 33，design §4.2 只列了投递台账）
#: - ``reconcile_runs`` / ``reconcile_conflicts``：对账结果表（Task 36，AC-10 的日报要落库）
#: - ``agent_sessions``：M9 会话表（偏差 D-28）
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

#: design §4.4 要求存在的唯一约束 —— PG 里 UNIQUE 约束即唯一索引
REQUIRED_UNIQUE_CONSTRAINTS = {
    "uq_tickets_ticket_no": "ticket_no",
    "uq_ticket_rounds_ticket_id_round_no": "ticket_id, round_no",
    "uq_verification_results_ticket_id_round_no": "ticket_id, round_no",
    "uq_evidence_packages_ticket_id_round_no": "ticket_id, round_no",
}

PARTITIONED_TABLES = ("outbox_events", "audit_logs")


@pytest.fixture(scope="module")
def ddl() -> str:
    """离线生成完整迁移链的 DDL（``alembic upgrade head --sql``）。"""
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    # 离线模式不建连接，但 env.py 仍要求一个 URL；给一个占位串即可
    config.set_main_option(
        "sqlalchemy.url", "postgresql+asyncpg://offline:offline@127.0.0.1:5432/offline_probe"
    )
    # 离线模式的 SQL 写到 config.output_buffer（不是返回值，也不是 config.stdout）
    buffer = io.StringIO()
    config.output_buffer = buffer
    config.stdout = buffer
    command.upgrade(config, "head", sql=True)
    return buffer.getvalue()


def _tables(sql: str) -> set[str]:
    """从 DDL 里取表名。

    分区子表（``CREATE TABLE x PARTITION OF y``）与分区维护函数里的动态建表
    都不带紧跟的 ``(``，因此不会误入。
    """
    return {
        match.group(1)
        for match in re.finditer(r"CREATE TABLE\s+(?:public\.)?(\w+)\s*\(", sql, re.IGNORECASE)
    }


def test_expected_tables_are_created(ddl: str) -> None:
    missing = EXPECTED_TABLES - _tables(ddl)
    assert not missing, f"迁移链未创建这些表：{sorted(missing)}"


@pytest.mark.parametrize("constraint", sorted(REQUIRED_UNIQUE_CONSTRAINTS))
def test_required_unique_constraint_exists(ddl: str, constraint: str) -> None:
    pattern = rf"CONSTRAINT\s+{constraint}\s+UNIQUE\s*\(([^)]*)\)"
    match = re.search(pattern, ddl, re.IGNORECASE)
    assert match, f"缺少唯一约束 {constraint}"
    columns = [c.strip() for c in match.group(1).split(",")]
    assert columns == [c.strip() for c in REQUIRED_UNIQUE_CONSTRAINTS[constraint].split(",")], (
        f"{constraint} 的列不符：{columns}"
    )


def test_partial_unique_index_on_tasks(ddl: str) -> None:
    """工单级互斥索引（EDGE-08）必须是**带谓词的唯一索引**。"""
    match = re.search(
        r"CREATE UNIQUE INDEX\s+uq_tasks_active_ticket.*?WHERE\s+(.+?);",
        ddl,
        re.IGNORECASE | re.DOTALL,
    )
    assert match, "缺少 uq_tasks_active_ticket 部分唯一索引"
    predicate = " ".join(match.group(1).split())
    for status in ("执行中", "排队中", "准备环境", "验证中"):
        assert status in predicate, f"互斥索引谓词缺少状态 {status}：{predicate}"


@pytest.mark.parametrize("table", PARTITIONED_TABLES)
def test_partitioned_by_created_at(ddl: str, table: str) -> None:
    match = re.search(
        rf"CREATE TABLE\s+(?:public\.)?{table}\s*\(.*?PARTITION BY RANGE\s*\(([^)]*)\)",
        ddl,
        re.IGNORECASE | re.DOTALL,
    )
    assert match, f"{table} 未声明为分区表"
    assert "created_at" in match.group(1), f"{table} 未按 created_at 分区"


def test_partitioned_table_primary_key_includes_partition_key(ddl: str) -> None:
    """PG 硬约束：分区表的主键必须含全部分区键 —— 否则建表直接被拒。"""
    for table in PARTITIONED_TABLES:
        match = re.search(
            rf"CREATE TABLE\s+(?:public\.)?{table}\s*\(.*?CONSTRAINT\s+pk_{table}\s+"
            r"PRIMARY KEY\s*\(([^)]*)\)",
            ddl,
            re.IGNORECASE | re.DOTALL,
        )
        assert match, f"缺少 {table} 的主键约束"
        assert "created_at" in match.group(1), (
            f"{table} 的主键必须包含分区键 created_at：{match.group(1)}"
        )


def test_no_naive_timestamp_columns(ddl: str) -> None:
    """所有时间列必须是带时区的类型 —— 裸 timestamp 不带时区信息，跨时区会错。"""
    offenders = re.findall(r"\btimestamp without time zone\b", ddl, re.IGNORECASE)
    assert not offenders, "存在不带时区的时间列"


def test_execution_env_type_forbids_vm(ddl: str) -> None:
    """红线 X14：v1 不提供云端 VM —— 数据库层直接挡住 ``type = 'vm'``。

    这条让 X14 的判据「``execution_envs`` 出现 ``type = vm`` 的行即越界」
    **可机械检测**，而不是靠代码评审记得别写。
    """
    match = re.search(
        r"CONSTRAINT\s+ck_execution_envs_type\s+CHECK\s*\((.+?)\)", ddl, re.IGNORECASE
    )
    assert match, "缺少 ck_execution_envs_type 约束"
    constraint = match.group(1)
    assert "'local'" in constraint, f"约束未允许 local：{constraint}"
    assert "'vm'" not in constraint, f"v1 不应有云端 VM，约束仍放行了 vm：{constraint}"


def test_tasks_env_type_forbids_vm(ddl: str) -> None:
    match = re.search(r"CONSTRAINT\s+ck_tasks_env_type\s+CHECK\s*\((.+?)\)", ddl, re.IGNORECASE)
    assert match, "缺少 ck_tasks_env_type 约束"
    assert "'vm'" not in match.group(1), (
        f"v1 不应有云端 VM，tasks.env_type 仍放行了 vm：{match.group(1)}"
    )
