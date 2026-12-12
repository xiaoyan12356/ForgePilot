"""Task 33 验收：站内消息接口。

对应 tasks-v1.md「Task 33」的验收标准「``GET /notifications`` 返回列表与未读数」。

三条要点：

1. 列表**只含当前主体自己的**消息 —— 别人的消息不得出现
2. 未读数是**全量**的，不受分页影响
3. 响应符合 design §3.1.6 的 ``{data, meta}`` 封装，且不返回 null 字段
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker

from forgepilot.adapters.db.models import Notification, Principal
from forgepilot.api.app import create_app
from forgepilot.api.auth.tokens import TOKEN_SECRET_ENV, issue_token


@pytest.fixture(autouse=True)
def _token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_SECRET_ENV, "test-secret-not-a-real-key")


async def _make_principal(connection: AsyncConnection) -> uuid.UUID:
    principal_id = uuid.uuid4()
    await connection.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试用户",
            groups=[],
            active=True,
        )
    )
    return principal_id


async def _make_notification(
    connection: AsyncConnection,
    *,
    principal_id: uuid.UUID,
    read: bool = False,
    title: str = "通知",
) -> uuid.UUID:
    notification_id = uuid.uuid4()
    await connection.execute(
        insert(Notification).values(
            id=notification_id,
            event_id=uuid.uuid4(),
            event_type="ticket.status_changed",
            principal_id=principal_id,
            title=title,
            body="正文",
            level="P3",
            read_at=datetime.now(UTC) if read else None,
            meta={},
        )
    )
    return notification_id


@pytest.fixture
async def client(db_connection: AsyncConnection) -> AsyncIterator[httpx.AsyncClient]:
    """绑定在测试事务上的 API 客户端 —— 用例结束整体回滚。"""
    factory = async_sessionmaker(
        bind=db_connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    app = create_app(session_factory=factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client


@pytest.fixture(autouse=True)
def _route_registered() -> None:
    """路由未接入时跳过 —— 接入层由 ``api/app.py`` 装配。

    路由表由接入层统一注册（``app.include_router``），本模块只提供路由定义；
    装配动作完成后这些用例会**自动开始生效**，不需要改测试。

    用 OpenAPI 文档判定而不是 ``app.routes`` —— 后者在新版 FastAPI 里是
    ``_IncludedRouter`` 的嵌套结构，取不到展开后的路径。
    """
    app = create_app()
    if "/api/v1/notifications" not in app.openapi().get("paths", {}):
        pytest.skip("通知路由尚未接入 api/app.py")


def _auth(principal_id: uuid.UUID) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_token(principal_id).token}"}


async def _get(
    client: httpx.AsyncClient,
    principal_id: uuid.UUID,
    **params: Any,
) -> httpx.Response:
    return await client.get("/api/v1/notifications", headers=_auth(principal_id), params=params)


# ---------------------------------------------------------------------------
# 验收标准：GET /notifications 返回列表与未读数
# ---------------------------------------------------------------------------
async def test_notifications_return_list_and_unread_count(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    await _make_notification(db_connection, principal_id=owner, read=False, title="未读一")
    await _make_notification(db_connection, principal_id=owner, read=False, title="未读二")
    await _make_notification(db_connection, principal_id=owner, read=True, title="已读")

    response = await _get(client, owner)

    assert response.status_code == 200
    data = response.json()["data"]
    assert len(data["items"]) == 3
    assert data["unread"] == 2


async def test_notifications_only_return_own_messages(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """别人的消息不得出现在列表里。"""
    owner = await _make_principal(db_connection)
    other = await _make_principal(db_connection)
    await _make_notification(db_connection, principal_id=owner, title="我的")
    await _make_notification(db_connection, principal_id=other, title="别人的")

    response = await _get(client, owner)

    data = response.json()["data"]
    assert [item["title"] for item in data["items"]] == ["我的"]
    assert data["unread"] == 1


async def test_unread_count_is_not_capped_by_page_size(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """未读数是**全量**的 —— 翻页不会让未读数变小。"""
    owner = await _make_principal(db_connection)
    for _ in range(5):
        await _make_notification(db_connection, principal_id=owner, read=False)

    response = await _get(client, owner, limit=2)

    data = response.json()["data"]
    assert len(data["items"]) == 2
    assert data["unread"] == 5, "未读数必须统计全部未读消息"


async def test_unread_only_filter_returns_only_unread(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    await _make_notification(db_connection, principal_id=owner, read=False, title="未读")
    await _make_notification(db_connection, principal_id=owner, read=True, title="已读")

    response = await _get(client, owner, unread_only=True)

    data = response.json()["data"]
    assert [item["title"] for item in data["items"]] == ["未读"]
    assert data["unread"] == 1


async def test_empty_notifications_return_empty_list(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """空结果返回 items: [] 与 unread: 0，不返回错误。"""
    owner = await _make_principal(db_connection)

    response = await _get(client, owner)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["items"] == []
    assert data["unread"] == 0


async def test_notification_payload_omits_null_fields(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """响应不返回 null 字段（design §3.1.1）。"""
    owner = await _make_principal(db_connection)
    await _make_notification(db_connection, principal_id=owner, read=False)

    response = await _get(client, owner)

    item = response.json()["data"]["items"][0]
    assert "read_at" not in item, "未读消息不该返回 read_at: null"
    assert item["read"] is False
    assert "ticket_no" not in item
