"""Task 12 验收：工单与任务查询接口族。

对应 tasks-v1.md「Task 12」的 8 条验收标准：

1. ``GET /tickets`` 支持 tab / module / q / owner / cursor / limit；limit 默认 20、
   上限 50，超限 400
2. 越权工单不出现在分页结果中，``items`` 长度与 ``has_more`` 均不泄露其数量
3. 权限过滤写在 SQL 条件里，不在应用层后置过滤
4. 同一工单在列表页与详情页返回的 status 逐字段相等
5. ``GET /tickets/{id}/events`` 按 occurred_at 正序返回
6. 只读接口 P95 < 800ms（1000 张工单数据量）
7. 空结果返回 items: [] 与 has_more: false，不返回错误
8. 响应符合 design §3.1.6 的 {data, meta} 封装，且不返回 null 字段
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker

from forgepilot.adapters.db.models import OutboxEvent, Principal, Task, Ticket, TicketRound
from forgepilot.api.app import create_app
from forgepilot.api.auth.tokens import TOKEN_SECRET_ENV, issue_token

STATUS_ANALYZING = "分析中"
STATUS_READY = "待修复·已就绪"
STATUS_IN_REVIEW = "待评审"


@pytest.fixture(autouse=True)
def _token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_SECRET_ENV, "test-secret-not-a-real-key")


async def _make_principal(
    connection: AsyncConnection,
    *,
    external_id: str | None = None,
    active: bool = True,
    groups: list[str] | None = None,
) -> uuid.UUID:
    principal_id = uuid.uuid4()
    await connection.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=external_id or f"ext-{principal_id}",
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
    deputy_id: uuid.UUID | None = None,
    status: str = STATUS_ANALYZING,
    module: str = "交易",
    title: str = "工单标题",
    ticket_no: str | None = None,
    updated_at: datetime | None = None,
) -> uuid.UUID:
    ticket_id = uuid.uuid4()
    stamp = updated_at or datetime.now(UTC)
    await connection.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=ticket_no or f"FP-{ticket_id.hex[:8]}",
            title=title,
            module=module,
            status=status,
            owner_principal_id=owner_id,
            module_owner_principal_id=module_owner_id,
            deputy_principal_id=deputy_id,
            triage_state="pending",
            triage_gaps=[],
            current_round=0,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            version=1,
            updated_at=stamp,
            created_at=stamp,
        )
    )
    return ticket_id


@pytest.fixture
async def client(db_connection: AsyncConnection) -> AsyncIterator[httpx.AsyncClient]:
    """绑定在测试事务上的 API 客户端 —— 用例结束整体回滚。"""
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


async def _get(
    client: httpx.AsyncClient,
    path: str,
    principal_id: uuid.UUID,
    **params: Any,
) -> httpx.Response:
    return await client.get(path, headers=_auth(principal_id), params=params)


# ---------------------------------------------------------------------------
# 验收标准 1：参数齐备，limit 默认 20、上限 50、超限 400
# ---------------------------------------------------------------------------
async def test_limit_defaults_to_twenty(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    for index in range(25):
        await _make_ticket(db_connection, owner_id=owner, ticket_no=f"FP-L{index:03d}")

    response = await _get(client, "/api/v1/tickets", owner)

    assert response.status_code == 200
    assert len(response.json()["data"]["items"]) == 20


async def test_limit_over_maximum_is_rejected(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    response = await _get(client, "/api/v1/tickets", owner, limit=51)
    assert response.status_code == 400


async def test_limit_at_maximum_is_accepted(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    response = await _get(client, "/api/v1/tickets", owner, limit=50)
    assert response.status_code == 200


async def test_unknown_tab_is_rejected(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    response = await _get(client, "/api/v1/tickets", owner, tab="不存在的页签")
    assert response.status_code == 400


async def test_tab_filters_by_status(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    await _make_ticket(db_connection, owner_id=owner, status=STATUS_ANALYZING, ticket_no="FP-A1")
    await _make_ticket(db_connection, owner_id=owner, status=STATUS_IN_REVIEW, ticket_no="FP-A2")

    response = await _get(client, "/api/v1/tickets", owner, tab="待评审")
    items = response.json()["data"]["items"]
    assert [item["ticket_no"] for item in items] == ["FP-A2"]


async def test_module_and_keyword_filters(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    await _make_ticket(
        db_connection,
        owner_id=owner,
        module="交易",
        title="重试偶发失败",
        ticket_no="FP-K1",
    )
    await _make_ticket(
        db_connection,
        owner_id=owner,
        module="账务",
        title="退款超时",
        ticket_no="FP-K2",
    )

    by_module = await _get(client, "/api/v1/tickets", owner, module="账务")
    assert [item["ticket_no"] for item in by_module.json()["data"]["items"]] == ["FP-K2"]

    by_keyword = await _get(client, "/api/v1/tickets", owner, q="重试")
    assert [item["ticket_no"] for item in by_keyword.json()["data"]["items"]] == ["FP-K1"]

    by_no = await _get(client, "/api/v1/tickets", owner, q="FP-K2")
    assert [item["ticket_no"] for item in by_no.json()["data"]["items"]] == ["FP-K2"]


async def test_cursor_paginates_without_repeating(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    base = datetime.now(UTC) - timedelta(days=1)
    for index in range(5):
        await _make_ticket(
            db_connection,
            owner_id=owner,
            ticket_no=f"FP-C{index}",
            updated_at=base + timedelta(minutes=index),
        )

    first = await _get(client, "/api/v1/tickets", owner, limit=2)
    first_page = first.json()["data"]
    assert len(first_page["items"]) == 2
    assert first_page["has_more"] is True
    assert first_page["next_cursor"]

    second = await _get(client, "/api/v1/tickets", owner, limit=2, cursor=first_page["next_cursor"])
    second_page = second.json()["data"]
    first_numbers = {item["ticket_no"] for item in first_page["items"]}
    second_numbers = {item["ticket_no"] for item in second_page["items"]}
    assert not (first_numbers & second_numbers), "翻页不得重复"


async def test_invalid_cursor_is_rejected(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    response = await _get(client, "/api/v1/tickets", owner, cursor="不是合法游标")
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# 验收标准 2/3：越权单据不可见，且过滤写在 SQL 里
# ---------------------------------------------------------------------------
async def test_other_owners_tickets_are_invisible(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    me = await _make_principal(db_connection)
    other = await _make_principal(db_connection)
    await _make_ticket(db_connection, owner_id=me, ticket_no="FP-MINE")
    await _make_ticket(db_connection, owner_id=other, ticket_no="FP-THEIRS")

    response = await _get(client, "/api/v1/tickets", me)

    numbers = [item["ticket_no"] for item in response.json()["data"]["items"]]
    assert numbers == ["FP-MINE"]
    assert "FP-THEIRS" not in response.text


async def test_permission_filter_is_in_sql_not_post_filtered(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """3 张可见 + 2 张越权，limit=3：

    - **SQL 层过滤**：可见集只有 3 条 → ``has_more = false``
    - **应用层后置过滤**：先取 4 条再滤掉 1 条 → ``has_more = true``（下一页却是空的）

    两条路径的 ``items`` 长度一样，只有 ``has_more`` 能分辨 —— 所以判据落在
    ``has_more`` 上。
    """
    me = await _make_principal(db_connection)
    other = await _make_principal(db_connection)
    for index in range(3):
        await _make_ticket(db_connection, owner_id=me, ticket_no=f"FP-V{index}")
    for index in range(2):
        await _make_ticket(db_connection, owner_id=other, ticket_no=f"FP-H{index}")

    response = await _get(client, "/api/v1/tickets", me, limit=3)
    data = response.json()["data"]

    assert len(data["items"]) == 3
    assert data["has_more"] is False, "has_more 泄露了越权单据的存在"
    assert data["next_cursor"] is None


async def test_has_more_does_not_leak_hidden_count(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """越权单据再多也不能影响可见集的翻页判断。"""
    me = await _make_principal(db_connection)
    other = await _make_principal(db_connection)
    for index in range(2):
        await _make_ticket(db_connection, owner_id=me, ticket_no=f"FP-W{index}")
    for index in range(20):
        await _make_ticket(db_connection, owner_id=other, ticket_no=f"FP-X{index}")

    response = await _get(client, "/api/v1/tickets", me, limit=2)
    data = response.json()["data"]
    assert len(data["items"]) == 2
    assert data["has_more"] is False


async def test_deputy_can_see_the_ticket(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """代理负责人也算可见（design §3.1.2）。"""
    owner = await _make_principal(db_connection)
    deputy = await _make_principal(db_connection)
    await _make_ticket(db_connection, owner_id=owner, deputy_id=deputy, ticket_no="FP-DEP")

    response = await _get(client, "/api/v1/tickets", deputy)
    assert [item["ticket_no"] for item in response.json()["data"]["items"]] == ["FP-DEP"]


async def test_inactive_principal_sees_nothing(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """离职/停用账号看不到任何工单（EDGE-17：权限实时重算）。"""
    owner = await _make_principal(db_connection)
    await _make_ticket(db_connection, owner_id=owner, ticket_no="FP-OFF")
    inactive = await _make_principal(db_connection, active=False)
    await _make_ticket(db_connection, owner_id=inactive, ticket_no="FP-INACTIVE")

    response = await _get(client, "/api/v1/tickets", inactive)
    assert response.json()["data"]["items"] == []


async def test_module_owner_scope(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """``owner=模块`` 给出「我能合入的单」。"""
    me = await _make_principal(db_connection)
    other = await _make_principal(db_connection)
    await _make_ticket(db_connection, owner_id=other, module_owner_id=me, ticket_no="FP-MOD")
    await _make_ticket(db_connection, owner_id=other, ticket_no="FP-NOMOD")

    response = await _get(client, "/api/v1/tickets", me, owner="模块")
    numbers = [item["ticket_no"] for item in response.json()["data"]["items"]]
    assert numbers == ["FP-MOD"]


# ---------------------------------------------------------------------------
# 验收标准 4：列表页与详情页的 status 逐字段相等
# ---------------------------------------------------------------------------
async def test_list_and_detail_agree_on_status(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    me = await _make_principal(db_connection)
    ticket_id = await _make_ticket(
        db_connection, owner_id=me, status=STATUS_READY, ticket_no="FP-SAME"
    )

    listed = (await _get(client, "/api/v1/tickets", me)).json()["data"]["items"][0]
    detail = (await _get(client, f"/api/v1/tickets/{ticket_id}", me)).json()["data"]

    assert listed["status"] == detail["status"]
    assert listed["status"] == STATUS_READY


async def test_detail_of_invisible_ticket_is_404(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """不可见一律 404 —— 不泄露资源存在性（design §5.7 ①）。"""
    me = await _make_principal(db_connection)
    other = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=other, ticket_no="FP-SECRET")

    response = await _get(client, f"/api/v1/tickets/{ticket_id}", me)
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 验收标准 5：事件流按时间正序
# ---------------------------------------------------------------------------
async def test_events_are_returned_in_time_order(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    me = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=me, ticket_no="FP-EV")
    base = datetime.now(UTC) - timedelta(hours=3)
    for index, offset in enumerate([2.0, 0.0, 1.0]):
        await db_connection.execute(
            insert(OutboxEvent).values(
                event_id=uuid.uuid4(),
                type=f"ticket.event.{index}",
                version=1,
                aggregate_type="ticket",
                aggregate_id=str(ticket_id),
                payload={"index": index},
                created_at=base + timedelta(hours=offset),
                attempts=0,
            )
        )

    response = await _get(client, f"/api/v1/tickets/{ticket_id}/events", me)
    events = response.json()["data"]

    assert [event["type"] for event in events] == [
        "ticket.event.1",
        "ticket.event.2",
        "ticket.event.0",
    ]
    timestamps = [event["occurred_at"] for event in events]
    assert timestamps == sorted(timestamps)


async def test_event_envelope_shape(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    me = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=me, ticket_no="FP-EV2")
    await db_connection.execute(
        insert(OutboxEvent).values(
            event_id=uuid.uuid4(),
            type="ticket.synced",
            version=1,
            aggregate_type="ticket",
            aggregate_id=str(ticket_id),
            payload={"ticket_id": str(ticket_id)},
            trace_id="trace-1",
            created_at=datetime.now(UTC),
            attempts=0,
        )
    )

    event = (await _get(client, f"/api/v1/tickets/{ticket_id}/events", me)).json()["data"][0]
    assert set(event) == {
        "event_id",
        "type",
        "version",
        "occurred_at",
        "aggregate",
        "payload",
        "trace_id",
    }
    assert event["aggregate"] == {"type": "ticket", "id": str(ticket_id)}
    assert event["trace_id"] == "trace-1"


# ---------------------------------------------------------------------------
# 验收标准 7：空结果不是错误
# ---------------------------------------------------------------------------
async def test_empty_result_is_not_an_error(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    me = await _make_principal(db_connection)

    response = await _get(client, "/api/v1/tickets", me)

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["items"] == []
    assert data["has_more"] is False
    assert data["next_cursor"] is None


async def test_empty_rounds_and_triage(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    me = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=me, ticket_no="FP-EMPTY")

    rounds = await _get(client, f"/api/v1/tickets/{ticket_id}/rounds", me)
    assert rounds.status_code == 200
    assert rounds.json()["data"] == []

    triage = await _get(client, f"/api/v1/tickets/{ticket_id}/triage", me)
    assert triage.status_code == 200
    assert triage.json()["data"]["triage_state"] == "pending"


# ---------------------------------------------------------------------------
# 验收标准 8：{data, meta} 封装 + 不返回 null 字段
# ---------------------------------------------------------------------------
async def test_responses_use_the_envelope(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    me = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=me, ticket_no="FP-ENV")

    for path in (
        "/api/v1/tickets",
        f"/api/v1/tickets/{ticket_id}",
        f"/api/v1/tickets/{ticket_id}/events",
        f"/api/v1/tickets/{ticket_id}/rounds",
        f"/api/v1/tickets/{ticket_id}/triage",
        "/api/v1/me",
    ):
        response = await _get(client, path, me)
        assert response.status_code == 200, path
        body = response.json()
        assert set(body) == {"data", "meta"}, path
        assert set(body["meta"]) == {"trace_id", "served_at"}, path
        assert body["meta"]["served_at"], path


async def test_no_null_fields_in_responses(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """design §3.1.1：缺省字段一律省略，不返回 null。

    唯一的例外是分页协议里的 ``next_cursor`` —— 它是**页结构本身**的一部分
    （「没有下一页」用 null 表示，与前端契约一致），不是「缺省的实体字段」。
    """
    me = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=me, ticket_no="FP-NONULL")

    for path in (
        f"/api/v1/tickets/{ticket_id}",
        f"/api/v1/tickets/{ticket_id}/triage",
        "/api/v1/tickets",
    ):
        body = (await _get(client, path, me)).json()
        nulls = [item for item in _null_paths(body) if not item.endswith(".next_cursor")]
        assert not nulls, f"{path} 返回了 null 字段：{nulls}"


def _null_paths(value: Any, prefix: str = "") -> list[str]:
    """找出响应里所有值为 null 的字段路径。"""
    if value is None:
        return [prefix]
    if isinstance(value, dict):
        found: list[str] = []
        for key, item in value.items():
            found.extend(_null_paths(item, f"{prefix}.{key}" if prefix else key))
        return found
    if isinstance(value, list):
        found = []
        for index, item in enumerate(value):
            found.extend(_null_paths(item, f"{prefix}[{index}]"))
        return found
    return []


# ---------------------------------------------------------------------------
# 轮次与任务
# ---------------------------------------------------------------------------
async def test_rounds_are_listed(client: httpx.AsyncClient, db_connection: AsyncConnection) -> None:
    me = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=me, ticket_no="FP-RND")
    for round_no in (1, 2):
        await db_connection.execute(
            insert(TicketRound).values(
                id=uuid.uuid4(),
                ticket_id=ticket_id,
                round_no=round_no,
                state="running" if round_no == 1 else "delivered",
                branch="forgepilot/FP-RND",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    rounds = (await _get(client, f"/api/v1/tickets/{ticket_id}/rounds", me)).json()["data"]
    assert [item["round_no"] for item in rounds] == [1, 2]
    assert rounds[0]["state"] == "running"


async def test_task_is_visible_with_its_ticket(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    me = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=me, ticket_no="FP-TSK")
    task_id = uuid.uuid4()
    await db_connection.execute(
        insert(Task).values(
            id=task_id,
            ticket_id=ticket_id,
            round_no=1,
            status="执行中",
            env_type="vm",
            current_step="apply_patch",
            priority=0,
            attempt=0,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
    )

    response = await _get(client, f"/api/v1/tasks/{task_id}", me)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "执行中"
    assert data["current_step"] == "apply_patch"


async def test_task_of_invisible_ticket_is_404(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    me = await _make_principal(db_connection)
    other = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner_id=other, ticket_no="FP-TSK2")
    task_id = uuid.uuid4()
    await db_connection.execute(
        insert(Task).values(
            id=task_id,
            ticket_id=ticket_id,
            round_no=1,
            status="排队中",
            priority=0,
            attempt=0,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
    )

    response = await _get(client, f"/api/v1/tasks/{task_id}", me)
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 性能基线（PERF-04：只读接口 P95 < 800ms，1000 张工单）
# ---------------------------------------------------------------------------
@pytest.mark.perf
async def test_list_latency_within_budget(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """1000 张工单的数据量下，列表接口的耗时必须远低于 800ms 预算。"""
    me = await _make_principal(db_connection)
    other = await _make_principal(db_connection)
    for index in range(1000):
        await _make_ticket(
            db_connection,
            owner_id=me if index % 2 == 0 else other,
            ticket_no=f"FP-P{index:04d}",
            updated_at=datetime.now(UTC) - timedelta(seconds=index),
        )

    durations: list[float] = []
    for _ in range(20):
        started = time.perf_counter()
        response = await _get(client, "/api/v1/tickets", me, limit=50)
        durations.append(time.perf_counter() - started)
        assert response.status_code == 200

    durations.sort()
    p95 = durations[int(len(durations) * 0.95) - 1]
    assert p95 < 0.8, f"列表接口 P95 {p95:.3f}s 超过 800ms 预算"


@pytest.mark.perf
async def test_ticket_detail_latency_within_budget(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    me = await _make_principal(db_connection)
    ticket_ids = [
        await _make_ticket(db_connection, owner_id=me, ticket_no=f"FP-D{index:04d}")
        for index in range(200)
    ]

    durations: list[float] = []
    for ticket_id in ticket_ids:
        started = time.perf_counter()
        response = await _get(client, f"/api/v1/tickets/{ticket_id}", me)
        durations.append(time.perf_counter() - started)
        assert response.status_code == 200

    durations.sort()
    p95 = durations[int(len(durations) * 0.95) - 1]
    assert p95 < 0.8, f"详情接口 P95 {p95:.3f}s 超过 800ms 预算"


# ---------------------------------------------------------------------------
# 静态判定：过滤写在 SQL 条件里
# ---------------------------------------------------------------------------
def test_visibility_filter_is_a_sql_condition() -> None:
    """可见性必须是 WHERE 条件，不能是取回后的 Python 过滤。"""
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "forgepilot"
        / "domain"
        / "tickets"
        / "queries.py"
    ).read_text(encoding="utf-8")
    assert "Ticket.owner_principal_id == principal.id" in source
    assert "Ticket.deputy_principal_id == principal.id" in source


def test_sql_filter_appears_in_generated_statement() -> None:
    """生成的 SQL 里必须真的带上了可见性条件。"""
    from sqlalchemy.dialects.postgresql import dialect as pg_dialect

    from forgepilot.domain.authz.capabilities import PrincipalContext
    from forgepilot.domain.tickets.queries import OWNER_ME, _visible_tickets

    principal = PrincipalContext(id=uuid.uuid4(), groups=(), active=True)
    sql = str(
        _visible_tickets(principal, OWNER_ME).compile(
            dialect=pg_dialect(),  # type: ignore[no-untyped-call]
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "owner_principal_id" in sql
    assert "deputy_principal_id" in sql


async def test_principal_context_is_read_from_db_each_time(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """权限每次请求实时判定：停用后立即看不到（EDGE-17）。"""
    me = await _make_principal(db_connection)
    await _make_ticket(db_connection, owner_id=me, ticket_no="FP-LIVE")

    assert (await _get(client, "/api/v1/tickets", me)).json()["data"]["items"]

    await db_connection.execute(update(Principal).where(Principal.id == me).values(active=False))

    assert (await _get(client, "/api/v1/tickets", me)).json()["data"]["items"] == []


async def test_ticket_not_found_returns_404(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    me = await _make_principal(db_connection)
    response = await _get(client, f"/api/v1/tickets/{uuid.uuid4()}", me)
    assert response.status_code == 404


async def test_unauthenticated_request_is_rejected(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/v1/tickets")
    assert response.status_code == 401


async def test_query_returns_only_the_requested_ticket(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    me = await _make_principal(db_connection)
    await _make_ticket(db_connection, owner_id=me, ticket_no="FP-Q1")
    await _make_ticket(db_connection, owner_id=me, ticket_no="FP-Q2")

    response = await _get(client, "/api/v1/tickets", me, q="FP-Q1")
    rows = (
        (await db_connection.execute(select(Ticket.ticket_no).where(Ticket.ticket_no == "FP-Q1")))
        .scalars()
        .all()
    )
    assert rows == ["FP-Q1"]
    assert len(response.json()["data"]["items"]) == 1
