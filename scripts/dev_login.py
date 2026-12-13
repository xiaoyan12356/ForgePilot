"""开发登录助手：给演示主体签一个**真**令牌，并给出可直接粘进浏览器的命令。

前端登录页现在用的是占位令牌（``mock-engineer`` 之类），后端不认 —— 认证走的是
企业 SSO 回调（``POST /auth/sso/callback``），而 SSO 回调尚未落地。所以本地要
用界面，得往 ``localStorage`` 里塞一个**真**令牌。

令牌 30 分钟过期（design §5.1 的 access token TTL），过期了就重跑本脚本。

用法::

    FORGEPILOT_TOKEN_SECRET=local-dev-secret python scripts/dev_login.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from forgepilot.api.auth.tokens import issue_token  # noqa: E402

#: 演示主体（对应前端登录页那三个角色）
DEMO_NAMES = ("林子", "周敏", "陈默")

DB_URL = "postgresql://postgres:postgres@127.0.0.1:5432/forgepilot"
TOKEN_KEY = "forgepilot.token"  # noqa: S105 - localStorage 的键名，不是密钥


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


def main() -> int:
    principals = asyncio.run(_principals())
    if not principals:
        print(
            "库里没有演示主体 —— 先跑一次 scripts/smoke_e2e.py 或手动建一个 principal。",
            file=sys.stderr,
        )
        return 1

    print("把下面任意一行粘到**浏览器控制台**（F12 → Console），回车即可登录：\n")
    for name, principal_id in principals:
        token = issue_token(principal_id).token
        print(f"  // {name}")
        print(f"  localStorage.setItem('{TOKEN_KEY}', {json.dumps(token)}); location.reload();\n")
    print("登录后：http://localhost:5173/")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
