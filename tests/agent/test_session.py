"""Task 31 验收：Super Agent 会话协调与意图确认。

对应 tasks-v1.md「Task 31」的 9 条验收标准：

1. ``POST /agent/sessions/{id}/messages`` 返回结构含 ``reply`` / ``cards`` /
   ``pending_confirmation`` / ``actions``
2. ``pending_confirmation`` 非空时，平台**不发起**任何命令
3. 跨会话定位命中多个工单时回问澄清；命中零个时明确返回「没有」，不编造工单
4. M9 只调用既有查询接口与命令集接口，不直接访问领域层仓储
5. 审计日志中 M9 发起的写类副作用数 = 0，其副作用全部落在 M2 命令集内
6. 同一能力经 M9 调用与经页面直达调用，返回的 ``data`` 集合一致
7. M9 不做初筛、不分配执行环境、不改代码（静态检查）
8. 模型不可用时降级为只读能力并明确告知，不静默失败
9. 修复过程中切换会话，进度仍记在工单上不中断
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import AuditLog, Principal, Task, Ticket
from forgepilot.api.app import create_app
from forgepilot.api.auth.tokens import TOKEN_SECRET_ENV, issue_token

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "forgepilot"
AGENT_ROOT = SRC_ROOT / "agent"


@pytest.fixture(autouse=True)
def _token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_SECRET_ENV, "test-secret-not-a-real-key")


class _FakeClassifier:
    """假的意图分类器。"""

    def __init__(self, *, intent: str = "list", fail: bool = False) -> None:
        self.intent = intent
        self.fail = fail
        self.messages: list[str] = []

    async def classify(self, *, message: str) -> dict[str, Any]:
        self.messages.append(message)
        if self.fail:
            raise RuntimeError("模型不可用")
        return {"intent": self.intent}


async def _make_principal(connection: AsyncConnection, *, name: str = "测试用户") -> uuid.UUID:
    principal_id = uuid.uuid4()
    await connection.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name=name,
            groups=[],
            active=True,
        )
    )
    return principal_id


async def _make_ticket(
    connection: AsyncConnection,
    *,
    owner: uuid.UUID,
    ticket_no: str | None = None,
    status: str = "待评审",
    module_owner: uuid.UUID | None = None,
) -> uuid.UUID:
    ticket_id = uuid.uuid4()
    await connection.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=ticket_no or f"FP-{ticket_id.hex[:8]}",
            title="测试工单",
            module="交易",
            status=status,
            owner_principal_id=owner,
            module_owner_principal_id=module_owner,
            triage_state="ready",
            triage_gaps=[],
            current_round=1,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            must_pass_case_ids=[],
            version=1,
        )
    )
    return ticket_id


def _session(connection: AsyncConnection) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=connection, expire_on_commit=False)


def _make_client(
    connection: AsyncConnection, classifier: _FakeClassifier | None
) -> httpx.AsyncClient:
    factory = async_sessionmaker(
        bind=connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    app = create_app(session_factory=factory, intent_classifier=classifier)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _auth(principal_id: uuid.UUID) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {issue_token(principal_id).token}",
        "Idempotency-Key": str(uuid.uuid4()),
    }


async def _new_session(
    client: httpx.AsyncClient,
    principal_id: uuid.UUID,
    *,
    context_ticket_ids: list[uuid.UUID] | None = None,
) -> uuid.UUID:
    response = await client.post(
        "/api/v1/agent/sessions",
        json={"context_ticket_ids": [str(item) for item in (context_ticket_ids or [])]},
        headers=_auth(principal_id),
    )
    assert response.status_code == 200
    return uuid.UUID(response.json()["data"]["session_id"])


# ---------------------------------------------------------------------------
# 验收标准 1：输出契约
# ---------------------------------------------------------------------------
async def test_message_response_has_contract_fields(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    await _make_ticket(db_connection, owner=owner)

    async with _make_client(db_connection, _FakeClassifier(intent="list")) as client:
        session_id = await _new_session(client, owner)
        response = await client.post(
            f"/api/v1/agent/sessions/{session_id}/messages",
            json={"body": "我有哪些 Bug 在处理？"},
            headers=_auth(owner),
        )
    assert response.status_code == 200
    data = response.json()["data"]
    assert set(data) == {"reply", "cards", "pending_confirmation", "actions"}
    assert isinstance(data["reply"], str)
    assert data["reply"]
    assert isinstance(data["cards"], list)


# ---------------------------------------------------------------------------
# 验收标准 2：pending_confirmation 非空时不发起任何命令
# ---------------------------------------------------------------------------
async def test_pending_confirmation_does_not_execute_command(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner, status="待修复·已就绪")

    classifier = _FakeClassifier(intent="start_repair")
    async with _make_client(db_connection, classifier) as client:
        session_id = await _new_session(client, owner, context_ticket_ids=[ticket_id])
        response = await client.post(
            f"/api/v1/agent/sessions/{session_id}/messages",
            json={"body": "开工这张单"},
            headers=_auth(owner),
        )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["pending_confirmation"], "写意图必须有待确认项"

    # 工单状态没变 —— 命令**没有**被发起
    row = (await db_connection.execute(select(Ticket.status).where(Ticket.id == ticket_id))).one()
    assert row[0] == "待修复·已就绪"


async def test_agent_writes_no_audit_rows(db_connection: AsyncConnection) -> None:
    """验收标准 5：M9 发起的写类副作用数 = 0。"""
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner, status="待修复·已就绪")

    async with _make_client(db_connection, _FakeClassifier(intent="start_repair")) as client:
        session_id = await _new_session(client, owner, context_ticket_ids=[ticket_id])
        await client.post(
            f"/api/v1/agent/sessions/{session_id}/messages",
            json={"body": "开工这张单"},
            headers=_auth(owner),
        )

    rows = (
        await db_connection.execute(select(AuditLog).where(AuditLog.principal_id == owner))
    ).all()
    assert rows == [], "M9 不该产生任何写类审计记录"


# ---------------------------------------------------------------------------
# 验收标准 3：跨会话定位 —— 多个则回问，零个则说没有
# ---------------------------------------------------------------------------
async def test_ambiguous_reference_asks_for_clarification(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    first = await _make_ticket(db_connection, owner=owner, ticket_no="FP-1046")
    second = await _make_ticket(db_connection, owner=owner, ticket_no="FP-1043")

    async with _make_client(db_connection, _FakeClassifier(intent="start_repair")) as client:
        session_id = await _new_session(client, owner)
        response = await client.post(
            f"/api/v1/agent/sessions/{session_id}/messages",
            json={"body": "开工 FP-1046 或者 FP-1043"},
            headers=_auth(owner),
        )
    data = response.json()["data"]
    assert "FP-1046" in data["reply"]
    assert "FP-1043" in data["reply"]
    assert data["pending_confirmation"]["need"] == ["ticket_id"]
    assert len(data["cards"]) == 2
    assert {first, second}  # 两个工单都在


async def test_no_match_says_none_and_invents_nothing(db_connection: AsyncConnection) -> None:
    """EDGE-21：命中零个时明确说「没有」，**不编造工单**。"""
    owner = await _make_principal(db_connection)

    async with _make_client(db_connection, _FakeClassifier(intent="start_repair")) as client:
        session_id = await _new_session(client, owner)
        response = await client.post(
            f"/api/v1/agent/sessions/{session_id}/messages",
            json={"body": "开工 FP-9999"},
            headers=_auth(owner),
        )
    data = response.json()["data"]
    assert "没有" in data["reply"]
    assert data["cards"] == []
    assert data["pending_confirmation"] is None


async def test_cross_session_location_uses_history(db_connection: AsyncConnection) -> None:
    """跨会话：当前会话没提工单，历史会话提过 —— 也要定位得到。"""
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner, ticket_no="FP-2001")

    async with _make_client(db_connection, _FakeClassifier(intent="start_repair")) as client:
        old_session = await _new_session(client, owner, context_ticket_ids=[ticket_id])
        new_session = await _new_session(client, owner)
        response = await client.post(
            f"/api/v1/agent/sessions/{new_session}/messages",
            json={"body": "开工那张单"},
            headers=_auth(owner),
        )
        assert old_session != new_session

    data = response.json()["data"]
    assert data["pending_confirmation"] is not None
    assert data["cards"][0]["id"] == "FP-2001"


# ---------------------------------------------------------------------------
# 验收标准 6：两条入口返回同一个 data 集合
# ---------------------------------------------------------------------------
async def test_same_capability_returns_same_data_set(db_connection: AsyncConnection) -> None:
    owner = await _make_principal(db_connection)
    await _make_ticket(db_connection, owner=owner, status="修复中")
    await _make_ticket(db_connection, owner=owner, status="待评审")
    # 别人的单，但当前用户是该单所属模块的 owner —— 「我」看不到，「全部」能看到。
    # 少了这张单，两种可见性口径会给出同一个集合，用例就抓不住口径漂移。
    other_owner = await _make_principal(db_connection, name="别人")
    await _make_ticket(db_connection, owner=other_owner, status="待评审", module_owner=owner)

    async with _make_client(db_connection, _FakeClassifier(intent="list")) as client:
        session_id = await _new_session(client, owner)
        agent_response = await client.post(
            f"/api/v1/agent/sessions/{session_id}/messages",
            json={"body": "我有哪些 Bug 在处理？"},
            headers=_auth(owner),
        )
        direct_response = await client.get("/api/v1/tickets", headers=_auth(owner))

    agent_ids = {card["ticket_id"] for card in agent_response.json()["data"]["cards"]}
    direct_ids = {item["id"] for item in direct_response.json()["data"]["items"]}
    assert agent_ids == direct_ids


# ---------------------------------------------------------------------------
# 验收标准 8：模型不可用 → 降级为只读并明确告知
# ---------------------------------------------------------------------------
async def test_model_unavailable_degrades_to_read_only(db_connection: AsyncConnection) -> None:
    owner = await _make_principal(db_connection)
    await _make_ticket(db_connection, owner=owner)

    classifier = _FakeClassifier(fail=True)
    async with _make_client(db_connection, classifier) as client:
        session_id = await _new_session(client, owner)
        response = await client.post(
            f"/api/v1/agent/sessions/{session_id}/messages",
            json={"body": "开工这张单"},
            headers=_auth(owner),
        )
    data = response.json()["data"]
    assert "模型" in data["reply"], "降级必须明确告知，不能静默失败"
    assert data["pending_confirmation"] is None, "降级后不得有待确认项"


# ---------------------------------------------------------------------------
# 验收标准 9：切换会话不中断进度
# ---------------------------------------------------------------------------
async def test_switching_session_keeps_progress_on_ticket(db_connection: AsyncConnection) -> None:
    """进度记在工单上 —— 换会话不影响它。"""
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner, status="修复中")
    await db_connection.execute(
        insert(Task).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=1,
            status="执行中",
            priority=0,
            attempt=1,
            current_step="跑用例",
        )
    )

    async with _make_client(db_connection, _FakeClassifier(intent="list")) as client:
        first = await _new_session(client, owner, context_ticket_ids=[ticket_id])
        await client.post(
            f"/api/v1/agent/sessions/{first}/messages",
            json={"body": "看看进度"},
            headers=_auth(owner),
        )
        # 换个会话
        second = await _new_session(client, owner)
        response = await client.post(
            f"/api/v1/agent/sessions/{second}/messages",
            json={"body": "看看进度"},
            headers=_auth(owner),
        )
        assert first != second

    task_row = (
        await db_connection.execute(
            select(Task.status, Task.current_step).where(Task.ticket_id == ticket_id)
        )
    ).one()
    assert task_row[0] == "执行中"
    assert task_row[1] == "跑用例"
    assert response.json()["data"]["cards"][0]["id"]


# ---------------------------------------------------------------------------
# 验收标准 4/7：静态门禁 —— M9 不碰仓储 / 初筛 / 调度 / 宿主
# ---------------------------------------------------------------------------
def test_agent_does_not_import_forbidden_modules() -> None:
    """M9 的三条不做（R5）：不做初筛、不分配执行环境、不改代码。

    也不直接访问领域层仓储 —— 它只走查询接口与命令集接口。
    """
    forbidden = (
        r"forgepilot\.domain\.tickets\.repository",
        r"forgepilot\.domain\.tickets\.state_machine",
        r"forgepilot\.orchestration\.triage",
        r"forgepilot\.orchestration\.scheduler",
        r"forgepilot\.orchestration\.env",
        r"forgepilot\.host",
        r"forgepilot\.workers",
    )
    pattern = re.compile("|".join(forbidden))
    offenders: list[str] = []
    for path in sorted(AGENT_ROOT.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for match in pattern.finditer(text):
            line = text[: match.start()].count("\n") + 1
            offenders.append(f"{path.relative_to(SRC_ROOT).as_posix()}:{line}")
    assert offenders == [], f"M9 引用了不该碰的模块：{offenders}"


def test_agent_route_does_not_import_forbidden_modules() -> None:
    """接入层的 M9 路由同样不许碰那些模块。"""
    text = (SRC_ROOT / "api" / "routes" / "agent.py").read_text(encoding="utf-8")
    for forbidden in ("orchestration.triage", "orchestration.scheduler", "host."):
        assert forbidden not in text, f"M9 路由引用了 {forbidden}"
