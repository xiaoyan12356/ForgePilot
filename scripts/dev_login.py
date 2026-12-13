"""开发登录助手：给演示主体签一个**真**令牌，并给出可直接粘进浏览器的命令。

前端登录页现在用的是占位令牌（``mock-engineer`` 之类），后端不认 —— 认证走的是
企业 SSO 回调（``POST /auth/sso/callback``），而 SSO 回调尚未落地。所以本地要
用界面，得往 ``localStorage`` 里塞一个**真**令牌。

令牌 30 分钟过期（design §5.1 的 access token TTL），过期了就重跑本脚本。

用法（PowerShell）::

    .\\.venv\\Scripts\\python.exe scripts\\dev_login.py

未设 ``FORGEPILOT_TOKEN_SECRET`` 时用开发默认密钥 —— **后端必须用同一个密钥启动**，
否则令牌签得出来但验不过（401）。脚本会把两种启动方式打出来。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from forgepilot.api.auth.tokens import TOKEN_SECRET_ENV, issue_token  # noqa: E402

#: 未设环境变量时的开发默认密钥 —— 后端要用同一个密钥启动
DEFAULT_DEV_SECRET = "local-dev-secret"  # noqa: S105 - 本地开发用的固定密钥，不是真凭据

#: 演示主体（对应前端登录页那三个角色）
DEMO_NAMES = ("林子", "周敏", "陈默")

DB_URL = "postgresql://postgres:postgres@127.0.0.1:5432/forgepilot"
TOKEN_KEY = "forgepilot.token"  # noqa: S105 - localStorage 的键名，不是密钥

DB_ENV = "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/forgepilot"
UVICORN = ".venv/Scripts/python.exe -m uvicorn forgepilot.api.app:create_app --factory --port 8000"


async def _principals() -> list[tuple[str, uuid.UUID]]:
    import asyncpg  # type: ignore[import-untyped]

    conn = await asyncpg.connect(DB_URL)
    try:
        rows = await conn.fetch(
            "SELECT name, id FROM principals WHERE name = ANY($1::text[]) ORDER BY created_at",
            list(DEMO_NAMES),
        )
    finally:
        await conn.close()
    return [(row["name"], row["id"]) for row in rows]


def _restart_hint(secret: str) -> list[str]:
    """后端重启命令（两种 shell 都给一份）。"""
    ps = [
        "  PowerShell:",
        f'    $env:FORGEPILOT_TOKEN_SECRET="{secret}"',
        f'    $env:DATABASE_URL="{DB_ENV}"',
        "    " + UVICORN.replace(".venv/Scripts", ".\\.venv\\Scripts"),
        "  bash:",
        f'    FORGEPILOT_TOKEN_SECRET="{secret}" \\',
        f"    DATABASE_URL={DB_ENV} \\",
        "    " + UVICORN,
    ]
    return ps


def main() -> int:
    principals = asyncio.run(_principals())
    if not principals:
        print(
            "库里没有演示主体 —— 先跑一次 scripts/smoke_e2e.py 或手动建一个 principal。",
            file=sys.stderr,
        )
        return 1

    secret = os.environ.get(TOKEN_SECRET_ENV, DEFAULT_DEV_SECRET)
    if TOKEN_SECRET_ENV not in os.environ:
        # 签发模块直接读环境变量 —— 得先把它放进去
        os.environ[TOKEN_SECRET_ENV] = secret
    if secret == DEFAULT_DEV_SECRET:
        print("（未设 FORGEPILOT_TOKEN_SECRET，用的是开发默认密钥 —— 后端也要用同一个）\n")

    print("把下面任意一行粘到**浏览器控制台**（F12 → Console），回车即可登录：\n")
    for name, principal_id in principals:
        token = issue_token(principal_id).token
        print(f"  // {name}")
        print(f"  localStorage.setItem('{TOKEN_KEY}', {json.dumps(token)}); location.reload();\n")
    print("登录后：http://localhost:5173/")
    print("\n后端若不是用这个密钥起的，重启它：")
    for line in _restart_hint(secret):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
