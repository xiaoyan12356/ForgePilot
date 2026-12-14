"""CI 闸门：目标数据库必须可达。

数据库用例在库不可达时会 **skip**，这在 CI 里会造成「全绿但什么都没验」的假通过。
本脚本把「库必须可用」变成显式的失败条件。

用法：
    TEST_DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/db python scripts/check_db.py
"""

from __future__ import annotations

import asyncio
import os
import sys

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


async def main() -> int:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        print("未设置 TEST_DATABASE_URL / DATABASE_URL", file=sys.stderr)
        return 2

    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except Exception as exc:
        print(f"数据库不可用：{url}\n{exc}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()

    print(f"数据库可达：{url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
