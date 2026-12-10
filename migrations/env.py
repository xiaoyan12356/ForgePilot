"""Alembic 运行环境（异步版）。

连接串一律从 ``DATABASE_URL`` 读取，仓库内不落任何连接信息（design §5.2）。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from forgepilot.adapters.db import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

DEFAULT_URL = "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/forgepilot"


def get_url() -> str:
    """连接串来源优先级：Alembic 配置项 > ``DATABASE_URL`` 环境变量。

    配置项优先是为了让测试夹具能以编程方式指定目标库；命令行用法下
    ``alembic.ini`` 里的 ``sqlalchemy.url`` 为空，因此仍走环境变量。
    """
    url = config.get_main_option("sqlalchemy.url") or os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError(
            "未提供 DATABASE_URL。设置环境变量后再运行迁移，例如："
            "DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/db"
        )
    return url


def run_migrations_offline() -> None:
    context.configure(
        url=get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def partition_child_tables(connection: Connection) -> set[str]:
    """列出当前 schema 下所有分区子表名。

    Alembic 不理解 PostgreSQL 声明式分区：autogenerate 会把分区子表当成
    「模型里没有的多余表」，进而生成 DROP TABLE 把线上分区连同数据一起删掉。
    因此比对时必须显式排除这些子表。
    """
    rows: Sequence[str] = (
        connection.execute(
            text(
                """
                SELECT child.relname
                FROM pg_class AS child
                JOIN pg_inherits AS inh ON inh.inhrelid = child.oid
                JOIN pg_namespace AS ns ON ns.oid = child.relnamespace
                WHERE ns.nspname = current_schema()
                """
            )
        )
        .scalars()
        .all()
    )
    return set(rows)


def do_run_migrations(connection: Connection) -> None:
    # 分区子表名必须**惰性**查询：若在 Alembic 建立事务之前先执行 SELECT，
    # 连接上会残留一个未提交事务，Alembic 的 begin_transaction() 退化成 SAVEPOINT，
    # 外层事务永不提交，整次迁移（含 DDL）会被回滚。
    children: set[str] | None = None

    def include_object(
        obj: object,
        name: str | None,
        type_: str,
        reflected: bool,
        compare_to: object,
    ) -> bool:
        nonlocal children
        if type_ != "table":
            return True
        if children is None:
            children = partition_child_tables(connection)
        return name not in children

    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = get_url()
    connectable = async_engine_from_config(
        configuration, prefix="sqlalchemy.", poolclass=pool.NullPool
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
