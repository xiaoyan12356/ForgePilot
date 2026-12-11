"""测试用数据库夹具：空库重建、迁移执行、用例隔离。

约定：
- 目标库由 ``TEST_DATABASE_URL`` 指定；未设置时从 ``DATABASE_URL`` 换库名推导
- 会话级：把 public schema 清空后跑一遍 ``alembic upgrade head``，得到真正的「空库迁移」结果
- 函数级：连接包在事务里、用例结束回滚，实现零成本隔离
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    create_async_engine,
)

from forgepilot.adapters.db import Base

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TEST_URL = "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/forgepilot_test"

# 不参与 TRUNCATE 的表
NON_TRUNCATABLE = frozenset({"alembic_version"})


def resolve_test_database_url() -> str:
    explicit = os.environ.get("TEST_DATABASE_URL")
    if explicit:
        return explicit
    base = os.environ.get("DATABASE_URL")
    if not base:
        return DEFAULT_TEST_URL
    parts = urlsplit(base)
    return urlunsplit(parts._replace(path="/forgepilot_test"))


def run_migrations(url: str, revision: str = "head") -> None:
    """以编程方式执行 Alembic 迁移。"""
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    # ConfigParser 会对 % 做插值，密码里的 % 必须转义
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(config, revision)


def business_tables() -> list[str]:
    return sorted(name for name in Base.metadata.tables if name not in NON_TRUNCATABLE)


async def _assert_reachable(url: str) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    finally:
        await engine.dispose()


async def _reset_schema(url: str) -> None:
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as connection:
            await connection.execute(text("DROP SCHEMA public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public"))
    finally:
        await engine.dispose()


@pytest.fixture(scope="session")
def test_database_url() -> str:
    """会话级夹具保持**同步**：Alembic 的 env.py 内部用 asyncio.run 跑迁移，
    若在 pytest-asyncio 的事件循环里调用会抛「loop already running」。"""
    url = resolve_test_database_url()
    try:
        asyncio.run(_assert_reachable(url))
    except Exception as exc:
        pytest.skip(f"PostgreSQL 不可用（{url}），跳过数据库用例：{exc}")
    return url


@pytest.fixture(scope="session")
def migrated_database(test_database_url: str) -> str:
    """把 public schema 清空后执行全量迁移。"""
    asyncio.run(_reset_schema(test_database_url))
    run_migrations(test_database_url)
    return test_database_url


@pytest_asyncio.fixture
async def db_connection(migrated_database: str) -> AsyncIterator[AsyncConnection]:
    """函数级连接，包在一个事务里，用例结束回滚。

    不用 TRUNCATE 清表：本库有 24 个关系（含分区子表），每次 TRUNCATE 要加
    ACCESS EXCLUSIVE 锁，实测 ~2.5s/次；事务回滚是零成本的隔离手段。
    """
    engine = create_async_engine(migrated_database)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                yield connection
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db_engine(migrated_database: str) -> AsyncIterator[AsyncEngine]:
    """需要自行管理事务的用例使用；不自动清表，调用方负责隔离。"""
    engine = create_async_engine(migrated_database)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db_session(migrated_database: str) -> AsyncIterator[AsyncSession]:
    """绑定在事务里的会话：用例结束回滚。

    领域层函数签名是 ``AsyncSession``（应用真实调用方式），测试也用会话而不是
    裸连接，避免为了迁就类型而在测试里到处 ``cast``。
    """
    engine = create_async_engine(migrated_database)
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            session = AsyncSession(bind=connection, expire_on_commit=False)
            try:
                yield session
            finally:
                await session.close()
                await transaction.rollback()
    finally:
        await engine.dispose()
