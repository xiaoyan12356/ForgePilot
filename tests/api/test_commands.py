"""Task 13 验收：工单命令集接口。

对应 tasks-v1.md「Task 13」的 9 条验收标准：

1. 请求体含 ``target_status`` 或未知 command → 400 ``INVALID_COMMAND``，且**不发生任何状态变更**
2. 5 个命令各自的前置状态不满足时 → 409 ``TICKET_STATE_INVALID``
3. ``start_repair`` 在该单已有在途任务时 → 409 ``TASK_ALREADY_RUNNING``
4. ``start_repair`` 成功时新建 round（``round_no`` 从 1 递增）并把工单置为「修复中」
5. ``request_changes`` 不新建工单，在同一 ``ticket_id`` 上 ``round_no`` 递增
6. ``request_changes`` 的前置意见不存在时 → 422，且不创建新 round
7. ``submit_missing_info`` 触发重新初筛，工单经「分析中」回到「待修复·已就绪 / 待补充」
8. 写接口 P95 < 1.5s
9. 命令集接口是**唯一**改变工单状态的对外入口（静态扫描）
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker

from forgepilot.adapters.db.models import (
    Opinion,
    OutboxEvent,
    Principal,
    Task,
    Ticket,
    TicketRound,
)
from forgepilot.api.app import create_app
from forgepilot.api.auth.tokens import TOKEN_SECRET_ENV, issue_token

SRC = Path(__file__).resolve().parents[2] / "src"

STATUS_ANALYZING = "分析中"
STATUS_NEED_INFO = "待修复·待补充"
STATUS_READY = "待修复·已就绪"
STATUS_FIXING = "修复中"
STATUS_IN_REVIEW = "待评审"
STATUS_DONE = "已完成"
STATUS_FAILED = "失败"

REPAIR_GROUP = "forgepilot.repair"


@pytest.fixture(autouse=True)
def _token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_SECRET_ENV, "test-secret-not-a-real-key")


async def _make_principal(
    connection: AsyncConnection,
    *,
    groups: list[str] | None = None,
    active: bool = True,
) -> uuid.UUID:
    principal_id = uuid.uuid4()
    await connection.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试用户",
            groups=groups or [],
            active=active,
        )
    )
    return principal_id


async def _make_ticket(
    connection: AsyncConnection,
    *,
    owner_id: uuid.UUID,
    module_owner_id: uuid.UUID | None = None,
    status: str = STATUS_READY,
    current_round: int = 0,
) -> uuid.UUID:
    ticket_id = uuid.uuid4()
    await connection.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="测试工单",
            module="交易",
            status=status,
            owner_principal_id=owner_id,
            module_owner_principal_id=module_owner_id,
            triage_state="pending",
            triage_gaps=[],
            current_round=current_round,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            version=1,
        )
    )
    return ticket_id


async def _make_task(
    connection: AsyncConnection,
    *,
    ticket_id: uuid.UUID,
    status: str = "执行中",
    round_no: int = 1,
) -> uuid.UUID:
    task_id = uuid.uuid4()
    await connection.execute(
        insert(Task).values(
            id=task_id,
            ticket_id=ticket_id,
            round_no=round_no,
            status=status,
            priority=0,
            attempt=0,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
    )
    return task_id


async def _make_opinion(
    connection: AsyncConnection,
    *,
    ticket_id: uuid.UUID,
    author_id: uuid.UUID,
    status: str = "PENDING_NEXT_ROUND",
) -> uuid.UUID:
    opinion_id = uuid.uuid4()
    await connection.execute(
        insert(Opinion).values(
            id=opinion_id,
            ticket_id=ticket_id,
            author_principal_id=author_id,
            body="这里要改一下",
            status=status,
            anchor_type="none",
            anchor=None,
            created_at=datetime.now(UTC),
        )
    )
    return opinion_id


@pytest.fixture
async def client(db_connection: AsyncConnection) -> AsyncIterator[httpx.AsyncClient]:
    # create_savepoint：会话的 commit / rollback 只作用在外层事务里的保存点上，
    # 外层事务仍由夹具统一回滚 —— 否则接口一提交就把用例数据提交掉了
    factory = async_sessionmaker(
        bind=db_connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    app = create_app(session_factory=factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client


def _auth(principal_id: uuid.UUID) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_token(principal_id).token}"}


async def _post(
    client: httpx.AsyncClient,
    ticket_id: uuid.UUID,
    principal_id: uuid.UUID,
    body: dict[str, Any],
    *,
    key: str | None = None,
) -> httpx.Response:
    headers = _auth(principal_id)
    headers["Idempotency-Key"] = key or str(uuid.uuid4())
    return await client.post(f"/api/v1/tickets/{ticket_id}/commands", json=body, headers=headers)


async def _status_of(connection: AsyncConnection, ticket_id: uuid.UUID) -> str:
    row = (await connection.execute(select(Ticket.status).where(Ticket.id == ticket_id))).one()
    return row[0]


# ---------------------------------------------------------------------------
# 验收标准 1：未知命令 / target_status → 400 INVALID_COMMAND，且无状态变更
# ---------------------------------------------------------------------------
async def test_unknown_command_is_rejected(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=owner)

    response = await _post(client, ticket_id, owner, {"command": "force_merge", "params": {}})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_COMMAND"
    assert await _status_of(db_connection, ticket_id) == STATUS_READY


async def test_target_status_in_body_is_rejected(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """客户端不得指定目标状态（EDGE-26、D12）。"""
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=owner)

    response = await _post(
        client,
        ticket_id,
        owner,
        {"command": "start_repair", "params": {"env": "vm", "target_status": STATUS_DONE}},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_COMMAND"
    assert await _status_of(db_connection, ticket_id) == STATUS_READY
    rounds = (
        await db_connection.execute(
            select(TicketRound.id).where(TicketRound.ticket_id == ticket_id)
        )
    ).all()
    assert rounds == [], "被拒的命令不得留下轮次"


async def test_top_level_target_status_is_rejected(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=owner)

    response = await _post(
        client,
        ticket_id,
        owner,
        {"command": "start_repair", "params": {"env": "vm"}, "target_status": STATUS_DONE},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_COMMAND"
    assert await _status_of(db_connection, ticket_id) == STATUS_READY


# ---------------------------------------------------------------------------
# 验收标准 2：前置状态不满足 → 409 TICKET_STATE_INVALID
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("command", "status"),
    [
        ("start_repair", STATUS_ANALYZING),
        ("start_repair", STATUS_IN_REVIEW),
        ("submit_missing_info", STATUS_READY),
        ("submit_missing_info", STATUS_ANALYZING),
        ("re_triage", STATUS_READY),
        ("re_triage", STATUS_IN_REVIEW),
        ("request_changes", STATUS_ANALYZING),
        ("merge", STATUS_ANALYZING),
    ],
)
async def test_illegal_state_combination_returns_409(
    client: httpx.AsyncClient,
    db_connection: AsyncConnection,
    command: str,
    status: str,
) -> None:
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(
        db_connection, owner_id=owner, module_owner_id=owner, status=status
    )

    response = await _post(client, ticket_id, owner, {"command": command, "params": {}})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "TICKET_STATE_INVALID"
    assert await _status_of(db_connection, ticket_id) == status


async def test_state_invalid_lists_allowed_commands(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """409 的 details 里带当前状态允许的命令，前端据此禁用按钮。"""
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(
        db_connection, owner_id=owner, module_owner_id=owner, status=STATUS_IN_REVIEW
    )

    response = await _post(
        client, ticket_id, owner, {"command": "start_repair", "params": {"env": "vm"}}
    )

    error = response.json()["error"]
    assert error["code"] == "TICKET_STATE_INVALID"
    assert error["details"]["current_status"] == STATUS_IN_REVIEW
    assert "start_repair" not in error["details"]["allowed_commands"]


# ---------------------------------------------------------------------------
# 验收标准 3/4：start_repair
# ---------------------------------------------------------------------------
async def test_start_repair_rejected_when_task_already_running(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(db_connection, owner_id=owner)
    await _make_task(db_connection, ticket_id=ticket_id, status="执行中")

    response = await _post(
        client, ticket_id, owner, {"command": "start_repair", "params": {"env": "vm"}}
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "TASK_ALREADY_RUNNING"
    assert await _status_of(db_connection, ticket_id) == STATUS_READY


async def test_start_repair_opens_a_round(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(db_connection, owner_id=owner)

    response = await _post(
        client, ticket_id, owner, {"command": "start_repair", "params": {"env": "vm"}}
    )

    assert response.status_code == 202
    data = response.json()["data"]
    assert data["accepted"] is True
    assert data["command"] == "start_repair"
    assert data["resulting_status"] == STATUS_FIXING
    assert data["round"] == 1

    assert await _status_of(db_connection, ticket_id) == STATUS_FIXING
    rounds = (
        await db_connection.execute(
            select(TicketRound.round_no, TicketRound.state).where(
                TicketRound.ticket_id == ticket_id
            )
        )
    ).all()
    assert [row.round_no for row in rounds] == [1]
    assert rounds[0].state == "running"


async def test_start_repair_requires_permission_group(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """负责人但不在权限组内 → 403（design §3.1.2）。"""
    owner = await _make_principal(db_connection, groups=[])
    ticket_id = await _make_ticket(db_connection, owner_id=owner)

    response = await _post(
        client, ticket_id, owner, {"command": "start_repair", "params": {"env": "vm"}}
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN_NOT_OWNER"
    assert await _status_of(db_connection, ticket_id) == STATUS_READY


async def test_start_repair_rejects_unknown_env(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(db_connection, owner_id=owner)

    response = await _post(
        client, ticket_id, owner, {"command": "start_repair", "params": {"env": "远程机房"}}
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_COMMAND"
    assert await _status_of(db_connection, ticket_id) == STATUS_READY


# ---------------------------------------------------------------------------
# 验收标准 5/6：request_changes
# ---------------------------------------------------------------------------
async def test_request_changes_opens_next_round(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """返修**不新建工单**，在同一张单上递增 round_no（INV-3）。"""
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    reviewer = await _make_principal(db_connection)
    ticket_id = await _make_ticket(
        db_connection,
        owner_id=owner,
        module_owner_id=reviewer,
        status=STATUS_IN_REVIEW,
        current_round=1,
    )
    await _make_opinion(db_connection, ticket_id=ticket_id, author_id=reviewer)

    response = await _post(
        client, ticket_id, reviewer, {"command": "request_changes", "params": {}}
    )

    assert response.status_code == 202
    data = response.json()["data"]
    assert data["resulting_status"] == STATUS_FIXING
    assert data["round"] == 2

    assert await _status_of(db_connection, ticket_id) == STATUS_FIXING
    rounds = (
        await db_connection.execute(
            select(TicketRound.round_no).where(TicketRound.ticket_id == ticket_id)
        )
    ).all()
    assert [row.round_no for row in rounds] == [2], "返修不新建工单，只在原单上开下一轮"


async def test_request_changes_requires_an_opinion(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """前置意见不存在 → 422，且不创建新 round。"""
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    reviewer = await _make_principal(db_connection)
    ticket_id = await _make_ticket(
        db_connection,
        owner_id=owner,
        module_owner_id=reviewer,
        status=STATUS_IN_REVIEW,
        current_round=1,
    )

    response = await _post(
        client, ticket_id, reviewer, {"command": "request_changes", "params": {}}
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "REVIEW_OPINION_REQUIRED"
    assert await _status_of(db_connection, ticket_id) == STATUS_IN_REVIEW
    rounds = (
        await db_connection.execute(
            select(TicketRound.id).where(TicketRound.ticket_id == ticket_id)
        )
    ).all()
    assert rounds == [], "被拒的返修不得创建轮次"


async def test_request_changes_requires_module_owner(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """非模块 owner 返修 → 403（design §3.1.2、EDGE-25）。"""
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    reviewer = await _make_principal(db_connection)
    ticket_id = await _make_ticket(
        db_connection,
        owner_id=owner,
        module_owner_id=reviewer,
        status=STATUS_IN_REVIEW,
    )

    response = await _post(client, ticket_id, owner, {"command": "request_changes", "params": {}})

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN_NOT_OWNER"


# ---------------------------------------------------------------------------
# 验收标准 7：submit_missing_info 触发重新初筛
# ---------------------------------------------------------------------------
async def test_submit_missing_info_resets_triage(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(db_connection, owner_id=owner, status=STATUS_NEED_INFO)
    await db_connection.execute(
        update(Ticket).where(Ticket.id == ticket_id).values(triage_state="need_info")
    )

    response = await _post(
        client,
        ticket_id,
        owner,
        {"command": "submit_missing_info", "params": {"content": "复现步骤：连点三次重试"}},
    )

    assert response.status_code == 202
    assert response.json()["data"]["resulting_status"] == STATUS_ANALYZING

    row = (
        await db_connection.execute(
            select(Ticket.status, Ticket.triage_state).where(Ticket.id == ticket_id)
        )
    ).one()
    assert row.status == STATUS_ANALYZING
    assert row.triage_state == "pending", "补信息后必须重新初筛"


async def test_submit_missing_info_emits_command_event(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(db_connection, owner_id=owner, status=STATUS_NEED_INFO)

    await _post(
        client,
        ticket_id,
        owner,
        {"command": "submit_missing_info", "params": {"content": "复现步骤"}},
    )

    types = (
        (
            await db_connection.execute(
                select(OutboxEvent.type)
                .where(OutboxEvent.aggregate_id == str(ticket_id))
                .order_by(OutboxEvent.created_at, OutboxEvent.id)
            )
        )
        .scalars()
        .all()
    )
    assert "ticket.status_changed" in types
    assert "command.submit_missing_info" in types


async def test_re_triage_keeps_analyzing_state(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(db_connection, owner_id=owner, status=STATUS_ANALYZING)

    response = await _post(client, ticket_id, owner, {"command": "re_triage", "params": {}})

    assert response.status_code == 202
    assert response.json()["data"]["resulting_status"] == STATUS_ANALYZING
    row = (
        await db_connection.execute(
            select(Ticket.status, Ticket.triage_state).where(Ticket.id == ticket_id)
        )
    ).one()
    assert row.status == STATUS_ANALYZING
    assert row.triage_state == "pending"


async def test_re_triage_from_failed_state(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(db_connection, owner_id=owner, status=STATUS_FAILED)

    response = await _post(client, ticket_id, owner, {"command": "re_triage", "params": {}})

    assert response.status_code == 202
    assert response.json()["data"]["resulting_status"] == STATUS_ANALYZING


async def test_submit_missing_info_requires_owner(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    other = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=owner, status=STATUS_NEED_INFO)

    response = await _post(
        client, ticket_id, other, {"command": "submit_missing_info", "params": {"content": "x"}}
    )

    assert response.status_code == 403


# ---------------------------------------------------------------------------
# 幂等：同一 key 重复提交只产生一次副作用
# ---------------------------------------------------------------------------
async def test_same_idempotency_key_is_replayed(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(db_connection, owner_id=owner)
    key = str(uuid.uuid4())
    body = {"command": "start_repair", "params": {"env": "vm"}}

    first = await _post(client, ticket_id, owner, body, key=key)
    second = await _post(client, ticket_id, owner, body, key=key)

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.content == second.content, "同一幂等键必须逐字节回放"
    rounds = (
        await db_connection.execute(
            select(TicketRound.id).where(TicketRound.ticket_id == ticket_id)
        )
    ).all()
    assert len(rounds) == 1, "重复提交不得开第二个轮次"


async def test_command_requires_idempotency_key(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(db_connection, owner_id=owner)

    response = await client.post(
        f"/api/v1/tickets/{ticket_id}/commands",
        json={"command": "start_repair", "params": {"env": "vm"}},
        headers=_auth(owner),
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_PARAM"


# ---------------------------------------------------------------------------
# 验收标准 9：命令集是唯一的工单状态写入口（静态扫描）
# ---------------------------------------------------------------------------
def test_commands_route_is_the_only_status_write_entry() -> None:
    """全库只有状态机写 ``tickets.status``，接入层不得绕过转换表。"""
    offenders = sorted(
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if re_writes_ticket_status(path.read_text(encoding="utf-8"))
    )
    assert offenders == ["forgepilot/domain/tickets/state_machine.py"], (
        f"工单状态的写入口必须唯一，实际发现：{offenders}"
    )


def re_writes_ticket_status(text: str) -> bool:
    """判定一个文件是否**改写**了 ``tickets.status``（INSERT 不算流转）。"""
    import re

    if re.search(r"UPDATE\s+tickets\s+SET\s+status", text, re.IGNORECASE):
        return True
    if re.search(r"tickets\.update\([^)]*status", text, re.IGNORECASE):
        return True
    for match in re.finditer(r"update\(\s*Ticket\s*\)", text):
        start = match.end()
        marker = text.find(".values(", start)
        if marker == -1:
            continue
        index = marker + len(".values(")
        depth = 1
        collected: list[str] = []
        while index < len(text) and depth > 0:
            char = text[index]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    break
            collected.append(char)
            index += 1
        if re.search(r"\bstatus\s*=", "".join(collected)):
            return True
    return False


def test_command_endpoint_uses_the_named_command_set() -> None:
    """命令集是封闭的：路由只认 ``COMMAND_SPECS`` 里的命令。"""
    from forgepilot.domain.tickets.transitions import COMMAND_SPECS

    assert set(COMMAND_SPECS) == {
        "start_repair",
        "submit_missing_info",
        "re_triage",
        "request_changes",
        "merge",
    }


# ---------------------------------------------------------------------------
# 性能基线（写接口 P95 < 1.5s）
# ---------------------------------------------------------------------------
@pytest.mark.perf
async def test_command_latency_within_budget(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection, groups=[REPAIR_GROUP])
    ticket_ids = [await _make_ticket(db_connection, owner_id=owner) for _ in range(20)]

    durations: list[float] = []
    for ticket_id in ticket_ids:
        started = time.perf_counter()
        response = await _post(
            client, ticket_id, owner, {"command": "start_repair", "params": {"env": "vm"}}
        )
        durations.append(time.perf_counter() - started)
        assert response.status_code == 202

    durations.sort()
    p95 = durations[int(len(durations) * 0.95) - 1]
    assert p95 < 1.5, f"写接口 P95 {p95:.3f}s 超过 1.5s 预算"
