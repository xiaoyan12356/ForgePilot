"""端到端冒烟：起真服务 → 打真接口 → 核对真状态。

不是单元测试的替代品，是「这套东西现在真的跑得起来」的证据：
建工单 → 签令牌 → 会话对话 → 发命令 → 状态真的变了。

跑法::

    DATABASE_URL=postgresql+asyncpg://... FORGEPILOT_TOKEN_SECRET=... \\
      python -m uvicorn forgepilot.api.app:create_app --factory --port 8077 &
    python scripts/smoke_e2e.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:8077"
DB = "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/forgepilot"


def api(
    path: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """打一个接口，返回 (状态码, 解析后的体)。"""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(  # noqa: S310 - BASE 是固定的本地地址
        f"{BASE}{path}", data=data, method=method
    )
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
        request.add_header("Idempotency-Key", str(uuid.uuid4()))
    try:
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310 - 本地地址
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


async def _seed() -> tuple[uuid.UUID, str, uuid.UUID]:
    """建一个主体 + 一张可开工的工单，返回 (工单 id, 工单号, 主体 id)。"""
    import asyncpg  # type: ignore[import-untyped]

    conn = await asyncpg.connect(DB.replace("+asyncpg", ""))
    try:
        principal_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO principals (id, external_id, name, groups, active, created_at, updated_at)"
            " VALUES ($1, $2, $3, $4, true, now(), now())",
            principal_id,
            f"ext-{principal_id}",
            "冒烟用户",
            '["forgepilot.repair"]',
        )
        ticket_id = uuid.uuid4()
        ticket_no = f"FP-SMOKE-{ticket_id.hex[:6]}"
        await conn.execute(
            "INSERT INTO tickets (id, ticket_no, title, module, status, owner_principal_id,"
            " triage_state, triage_gaps, current_round, auto_fix_eligible, external_closed,"
            " external_merged, must_pass_case_ids, version, created_at, updated_at)"
            " VALUES ($1,$2,'冒烟工单','交易','待修复·已就绪',$3,'ready','[]'::jsonb,1,false,"
            "false,false,'[]'::jsonb,1,now(),now())",
            ticket_id,
            ticket_no,
            principal_id,
        )
        return ticket_id, ticket_no, principal_id
    finally:
        await conn.close()


def main() -> int:
    ticket_id, ticket_no, principal_id = asyncio.run(_seed())
    sys.path.insert(0, str(ROOT / "src"))
    from forgepilot.api.auth.tokens import issue_token

    # 令牌必须是**这张单的负责人** —— 库里可能有前几次冒烟留下的主体，
    # 随便挑一个会让「无权」看起来像「坏了」。
    token = issue_token(principal_id).token

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"  [{'OK ' if ok else 'FAIL'}] {name}{(' —— ' + detail) if detail else ''}")

    status, _ = api("/healthz")
    check("GET /healthz", status == 200, f"HTTP {status}")

    status, body = api("/api/v1/me", token=token)
    check("GET /api/v1/me", status == 200 and body["data"]["active"] is True, f"HTTP {status}")

    status, body = api("/api/v1/tickets", token=token)
    nos = {item["ticket_no"] for item in body.get("data", {}).get("items", [])}
    check("GET /api/v1/tickets", status == 200 and ticket_no in nos, f"HTTP {status}")

    status, body = api(
        "/api/v1/agent/sessions", method="POST", token=token, body={"context_ticket_ids": []}
    )
    session_id = body.get("data", {}).get("session_id")
    check("POST /api/v1/agent/sessions", status == 200 and bool(session_id), f"HTTP {status}")

    status, body = api(
        f"/api/v1/agent/sessions/{session_id}/messages",
        method="POST",
        token=token,
        body={"body": "我有哪些 Bug 在处理？"},
    )
    data = body.get("data", {})
    check(
        "POST /agent/sessions/{id}/messages",
        status == 200 and set(data) == {"reply", "cards", "pending_confirmation", "actions"},
        f"HTTP {status}",
    )

    status, body = api(
        f"/api/v1/tickets/{ticket_id}/commands",
        method="POST",
        token=token,
        body={"command": "start_repair", "params": {"env": "local"}},
    )
    check(
        "POST /tickets/{id}/commands (start_repair)",
        status == 202 and body.get("data", {}).get("resulting_status") == "修复中",
        f"HTTP {status} {body.get('data', {}).get('resulting_status')}",
    )

    status, body = api(f"/api/v1/tickets/{ticket_id}", token=token)
    check(
        "GET /tickets/{id} 状态已变",
        status == 200 and body["data"]["status"] == "修复中",
        body.get("data", {}).get("status", ""),
    )

    status, body = api(
        f"/api/v1/tickets/{ticket_id}/commands",
        method="POST",
        token=token,
        body={"command": "start_repair", "params": {}},
    )
    # 串行的第二次开工先撞的是**状态**检查（工单已是「修复中」）；
    # 真并发（状态还没变）才报「该单已有在途任务」。两者都是 409 拒绝。
    code = body.get("error", {}).get("code")
    check(
        "重复开工被拒（EDGE-08）",
        status == 409 and code in ("TASK_ALREADY_RUNNING", "TICKET_STATE_INVALID"),
        f"HTTP {status} {code}",
    )

    failed = [name for name, ok, _ in checks if not ok]
    print()
    if failed:
        print(f"冒烟失败：{failed}")
        return 1
    print(f"冒烟通过：{len(checks)}/{len(checks)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
