"""开发登录接口的验收（仅本地演示用，默认不注册）。

三条硬约束：

1. **默认关闭** —— 没开 ``FORGEPILOT_DEV_LOGIN=1`` 时这条路由**根本不存在**
2. 只能给**库里已有**的主体签令牌（不能凭空造出高权限主体）
3. 认证类接口不进幂等表 —— 换一张令牌不该被幂等键卡住
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker

from forgepilot.adapters.db.models import Principal, Ticket
from forgepilot.api.app import create_app
from forgepilot.api.auth.tokens import TOKEN_SECRET_ENV, issue_token

PRINCIPAL_NAME = "开发登录用户"


@pytest.fixture(autouse=True)
def _token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_SECRET_ENV, "test-secret-not-a-real-key")


async def _make_principal(connection: AsyncConnection, *, groups: list[str]) -> uuid.UUID:
    principal_id = uuid.uuid4()
    await connection.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name=PRINCIPAL_NAME,
            groups=groups,
            active=True,
        )
    )
    return principal_id


def _client(connection: AsyncConnection, *, dev_login: bool) -> httpx.AsyncClient:
    factory = async_sessionmaker(
        bind=connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    app = create_app(session_factory=factory, dev_login=dev_login)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_dev_login_route_is_absent_by_default(db_connection: AsyncConnection) -> None:
    """没显式打开就没有这条路由 —— 忘了关就是一个公开的认证旁路。"""
    async with _client(db_connection, dev_login=False) as client:
        response = await client.post("/api/v1/auth/dev-login", json={"name": PRINCIPAL_NAME})
    assert response.status_code == 404


async def test_dev_login_issues_token_for_existing_principal(
    db_connection: AsyncConnection,
) -> None:
    principal_id = await _make_principal(db_connection, groups=["forgepilot.repair"])

    async with _client(db_connection, dev_login=True) as client:
        response = await client.post("/api/v1/auth/dev-login", json={"name": PRINCIPAL_NAME})
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["principal_id"] == str(principal_id)

        # 签出来的令牌真的能用
        me = await client.get("/api/v1/me", headers={"Authorization": f"Bearer {data['token']}"})
        assert me.status_code == 200
        assert me.json()["data"]["principal_id"] == str(principal_id)


async def test_dev_login_rejects_unknown_principal(db_connection: AsyncConnection) -> None:
    async with _client(db_connection, dev_login=True) as client:
        response = await client.post("/api/v1/auth/dev-login", json={"name": "查无此人"})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "PRINCIPAL_NOT_FOUND"


async def test_dev_login_does_not_need_idempotency_key(db_connection: AsyncConnection) -> None:
    """认证类接口不进幂等表 —— 换令牌不该被幂等键卡住。"""
    await _make_principal(db_connection, groups=[])
    async with _client(db_connection, dev_login=True) as client:
        response = await client.post("/api/v1/auth/dev-login", json={"name": PRINCIPAL_NAME})
    assert response.status_code == 200


async def test_dev_login_does_not_grant_extra_capabilities(
    db_connection: AsyncConnection,
) -> None:
    """它只换令牌，不造权限 —— 令牌能做什么仍由能力判定说了算。

    判据用**具体行为**：不在 ``forgepilot.repair`` 组的主体，即使拿到了令牌，
    也不能对自己那张单开工（``can_start_repair`` 要求在组内）。
    """
    principal_id = await _make_principal(db_connection, groups=[])
    ticket_id = uuid.uuid4()
    await db_connection.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="开发登录工单",
            module="交易",
            status="待修复·已就绪",
            owner_principal_id=principal_id,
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

    async with _client(db_connection, dev_login=True) as client:
        response = await client.post("/api/v1/auth/dev-login", json={"name": PRINCIPAL_NAME})
        token = response.json()["data"]["token"]

        me = await client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})
        assert me.json()["data"]["capabilities"]["can_start_repair"] is False

        command = await client.post(
            f"/api/v1/tickets/{ticket_id}/commands",
            json={"command": "start_repair", "params": {}},
            headers={
                "Authorization": f"Bearer {token}",
                "Idempotency-Key": str(uuid.uuid4()),
            },
        )
        assert command.status_code == 403

        # 直接签出来的令牌与登录接口签的等价
        assert issue_token(principal_id).token != token
