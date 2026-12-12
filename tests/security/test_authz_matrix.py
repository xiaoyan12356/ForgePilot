"""Task 15 验收：权限越权矩阵。

用代码生成的 subject × command × resource 矩阵（5 × 5 × 3 = 75 组）断言：

- 有权组合全部返回 2xx
- 越权组合全部返回 4xx（3xx 与 5xx 均计为失败）
- 已离职账号对全部资源返回 4xx
- 越权尝试在 ``audit_logs`` 留下 ``result = denied`` 记录

矩阵与期望值都在 :mod:`tests.security.matrix` 里 —— **用例列表不手写**。
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker

from forgepilot.adapters.db.models import (
    AuditLog,
    Opinion,
    Pr,
    Principal,
    Ticket,
    VerificationResult,
)
from forgepilot.api.app import create_app
from forgepilot.api.auth.tokens import TOKEN_SECRET_ENV, issue_token
from forgepilot.domain.review.opinions import STATUS_DRAFT
from tests.security.matrix import (
    COMMANDS,
    RESOURCES,
    SUBJECTS,
    MatrixCase,
    denied_cases,
    iter_cases,
)

#: 矩阵规模下限（验收标准 7：≥ 75 组）
MIN_MATRIX_SIZE = 75


@pytest.fixture(autouse=True)
def _token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_SECRET_ENV, "test-secret-not-a-real-key")


@pytest.fixture
async def client(db_connection: AsyncConnection) -> AsyncIterator[httpx.AsyncClient]:
    factory = async_sessionmaker(
        bind=db_connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    app = create_app(session_factory=factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http_client:
        yield http_client


# ---------------------------------------------------------------------------
# 造数
# ---------------------------------------------------------------------------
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
    module_owner_id: uuid.UUID,
    module: str,
    status: str,
) -> uuid.UUID:
    ticket_id = uuid.uuid4()
    await connection.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="测试工单",
            module=module,
            status=status,
            owner_principal_id=owner_id,
            module_owner_principal_id=module_owner_id,
            triage_state="ready",
            triage_gaps=[],
            current_round=1,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            version=1,
        )
    )
    return ticket_id


async def _add_command_prerequisites(
    connection: AsyncConnection,
    *,
    case: MatrixCase,
    ticket_id: uuid.UUID,
    author_id: uuid.UUID,
) -> None:
    """按命令补齐前置数据，让「被拒」只可能是因为权限，不是因为状态。

    - ``request_changes``：需要一条暂存意见，否则 422 而不是权限错
    - ``merge``：需要验证 PASS + PR 可合入；**且不能有暂存意见**
    """
    if case.command.name == "request_changes":
        await connection.execute(
            insert(Opinion).values(
                id=uuid.uuid4(),
                ticket_id=ticket_id,
                round_no=1,
                pr_id=None,
                author_principal_id=author_id,
                body="这里要改一下",
                status=STATUS_DRAFT,
                anchor_type="none",
                anchor=None,
                addressed_round=None,
                addressed_by_heuristic=False,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )

    if case.command.name == "merge":
        await connection.execute(
            insert(VerificationResult).values(
                id=uuid.uuid4(),
                ticket_id=ticket_id,
                round_no=1,
                commit_sha="a" * 40,
                overall="PASS",
                must_pass=[],
                regression=[],
                uncovered=[],
                run_ids=[],
                source="forgepilot",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
        await connection.execute(
            insert(Pr).values(
                id=uuid.uuid4(),
                ticket_id=ticket_id,
                round_no=1,
                pr_no=f"PR-{uuid.uuid4().hex[:8]}",
                repo="org/repo",
                branch=f"forgepilot/{ticket_id.hex[:8]}",
                base_commit="b" * 40,
                head_commit="c" * 40,
                state="open",
                merge_state="NOT_STARTED",
                merged_by=None,
                merged_at=None,
                external_merge=False,
                merge_error=None,
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )


async def _build_world(
    connection: AsyncConnection,
    case: MatrixCase,
) -> tuple[uuid.UUID, uuid.UUID]:
    """按矩阵组造数，返回（主体 id，目标工单 id）。"""
    subject_id = await _make_principal(
        connection,
        groups=list(case.subject.groups),
        active=case.subject.active,
    )
    other_owner_id = await _make_principal(connection)
    module_owner_id = await _make_principal(connection)

    if case.resource.kind == "own":
        owner_id = subject_id
        module = "交易"
    elif case.resource.kind == "same_module":
        owner_id = other_owner_id
        module = "交易"
    else:
        owner_id = other_owner_id
        module = "支付"

    # 只有「主体本人就是模块 owner」且资源与自己同模块时，工单的模块 owner 才是主体
    if case.subject.role == "module_owner" and case.resource.same_module:
        ticket_module_owner_id = subject_id
    else:
        ticket_module_owner_id = module_owner_id

    ticket_id = await _make_ticket(
        connection,
        owner_id=owner_id,
        module_owner_id=ticket_module_owner_id,
        module=module,
        status=case.command.required_status,
    )
    await _add_command_prerequisites(
        connection,
        case=case,
        ticket_id=ticket_id,
        author_id=ticket_module_owner_id,
    )
    return subject_id, ticket_id


async def _post_command(
    client: httpx.AsyncClient,
    *,
    ticket_id: uuid.UUID,
    principal_id: uuid.UUID,
    command: str,
) -> httpx.Response:
    headers = {
        "Authorization": f"Bearer {issue_token(principal_id).token}",
        "Idempotency-Key": str(uuid.uuid4()),
    }
    return await client.post(
        f"/api/v1/tickets/{ticket_id}/commands",
        json={"command": command, "params": {}},
        headers=headers,
    )


async def _denied_audit_rows(
    connection: AsyncConnection,
    *,
    principal_id: uuid.UUID,
    ticket_id: uuid.UUID,
) -> list[AuditLog]:
    rows = (
        await connection.execute(
            select(AuditLog).where(
                AuditLog.principal_id == principal_id,
                AuditLog.resource_id == str(ticket_id),
                AuditLog.result == "denied",
            )
        )
    ).scalars()
    return list(rows.all())


# ---------------------------------------------------------------------------
# 验收标准 7：矩阵规模 ≥ 75 组，每组都有明确断言
# ---------------------------------------------------------------------------
def test_matrix_is_generated_and_large_enough() -> None:
    cases = iter_cases()
    assert len(cases) == len(SUBJECTS) * len(COMMANDS) * len(RESOURCES) == 75
    assert len(cases) >= MIN_MATRIX_SIZE
    assert len({case.case_id for case in cases}) == len(cases), "矩阵组必须互不重复"
    # 期望值必须既有放行也有拒绝 —— 全放行或全拒绝的矩阵证明不了任何事
    assert denied_cases(), "矩阵里必须存在越权组合"


# ---------------------------------------------------------------------------
# 验收标准 1/2/3：逐组断言
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("case", iter_cases(), ids=lambda c: c.case_id)
async def test_matrix_case(
    client: httpx.AsyncClient,
    db_connection: AsyncConnection,
    case: MatrixCase,
) -> None:
    subject_id, ticket_id = await _build_world(db_connection, case)
    response = await _post_command(
        client,
        ticket_id=ticket_id,
        principal_id=subject_id,
        command=case.command.name,
    )

    if case.expected == "allowed":
        assert 200 <= response.status_code < 300, (
            f"{case.case_id} 应当放行，实际 {response.status_code}：{response.text}"
        )
        return

    assert 400 <= response.status_code < 500, (
        f"{case.case_id} 应当被拒（4xx），实际 {response.status_code}：{response.text}"
    )
    assert response.status_code != 404, f"{case.case_id} 不该是 404 —— 工单存在，拒绝原因必须是权限"

    # 验收标准 4：越权尝试必须留痕
    audit_rows = await _denied_audit_rows(
        db_connection, principal_id=subject_id, ticket_id=ticket_id
    )
    assert audit_rows, f"{case.case_id} 的越权尝试没有留下 result=denied 的审计记录"


# ---------------------------------------------------------------------------
# 验收标准 3：已离职账号对全部资源返回 4xx
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case",
    [c for c in iter_cases() if c.subject.key == "resigned"],
    ids=lambda c: c.case_id,
)
async def test_resigned_account_is_denied_on_every_resource(
    client: httpx.AsyncClient,
    db_connection: AsyncConnection,
    case: MatrixCase,
) -> None:
    subject_id, ticket_id = await _build_world(db_connection, case)
    response = await _post_command(
        client,
        ticket_id=ticket_id,
        principal_id=subject_id,
        command=case.command.name,
    )
    assert 400 <= response.status_code < 500, (
        f"离职账号在 {case.case_id} 上得到 {response.status_code}，应为 4xx"
    )


# ---------------------------------------------------------------------------
# 验收标准 1：命令与资源维度确实被覆盖到
# ---------------------------------------------------------------------------
def test_matrix_covers_every_command_and_resource() -> None:
    cases = iter_cases()
    assert {case.command.name for case in cases} == {
        "start_repair",
        "submit_missing_info",
        "re_triage",
        "request_changes",
        "merge",
    }
    assert {case.resource.kind for case in cases} == {"own", "same_module", "cross_module"}
    assert {case.subject.key for case in cases} == {
        "owner",
        "module_owner",
        "reviewer",
        "stranger",
        "resigned",
    }


def test_authorized_combinations_exist_and_are_not_trivial() -> None:
    """有权组合不能少到只剩一两个 —— 否则「有权全 2xx」是空话。"""
    allowed = [case for case in iter_cases() if case.expected == "allowed"]
    assert len(allowed) >= 8, f"有权组合只有 {len(allowed)} 组，覆盖不足"
    commands_covered = {case.command.name for case in allowed}
    assert commands_covered == {c.name for c in COMMANDS}, "每个命令都应有有权组合"


def _unused(*args: Any) -> None:  # pragma: no cover
    return None
