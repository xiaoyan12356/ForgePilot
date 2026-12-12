"""Task 30 验收：合入执行与外部合入回读。

对应 tasks-v1.md「Task 30」的 8 条验收标准：

1. ``merge_state`` 按 ``NOT_STARTED → MERGING → MERGED / MERGE_FAILED`` 流转，非法流转被拒绝
2. 合入失败时回执标红、工单**不**置为 ``已完成``，可重试
3. 「合并失败」不触发「禁止重复合入」判定（与 ``MERGED`` 区分）
4. ``POST /prs/{id}/sync-merge-status`` 可回读外部合入，回写 ``external_merge = true``
   并把工单置为 ``已完成``
5. 外部合入后 ``GET /tickets/{id}`` 不再显示可合入动作，且 ``request_changes`` 被拒绝
6. 合入成功发出 ``pr.merged`` 事件，``external`` 字段区分内部 / 外部合入
7. 合入执行是**异步受理**语义（返回受理凭据），不阻塞请求至合入完成
8. 后台任务不得自动触发合入（X4）
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import (
    OutboxEvent,
    Pr,
    Principal,
    Ticket,
    TicketRound,
    VerificationResult,
)
from forgepilot.api.app import create_app
from forgepilot.api.auth.tokens import TOKEN_SECRET_ENV, issue_token
from forgepilot.domain.delivery.merge import MergeService
from forgepilot.domain.delivery.merge_state import (
    MERGE_EVENT_FAIL,
    MERGE_EVENT_START,
    MERGE_EVENT_SUCCEED,
    MERGE_FAILED,
    MERGE_MERGED,
    MERGE_MERGING,
    MERGE_NOT_STARTED,
    MergeStateError,
    next_merge_state,
)
from forgepilot.domain.errors import DomainError
from forgepilot.domain.events.publisher import PR_MERGE_FAILED, PR_MERGE_REQUESTED, PR_MERGED

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "forgepilot"

STATUS_IN_REVIEW = "待评审"
STATUS_DONE = "已完成"


@pytest.fixture(autouse=True)
def _token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_SECRET_ENV, "test-secret-not-a-real-key")


class _FakeGit:
    """假 Git 平台。"""

    def __init__(self, *, fail_merge: bool = False, state: str = "open") -> None:
        self.fail_merge = fail_merge
        self.state = state
        self.merge_calls: list[dict[str, Any]] = []
        self.read_calls: list[dict[str, Any]] = []

    async def merge_pull_request(self, **kwargs: Any) -> Any:
        self.merge_calls.append(kwargs)
        if self.fail_merge:
            raise RuntimeError("平台侧合入失败")
        return SimpleNamespace(body={"merged": True})

    async def get_pull_request(self, **kwargs: Any) -> Any:
        self.read_calls.append(kwargs)
        return SimpleNamespace(body={"state": self.state})


async def _make_principal(session: AsyncSession | AsyncConnection) -> uuid.UUID:
    principal_id = uuid.uuid4()
    await session.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试用户",
            groups=[],
            active=True,
        )
    )
    return principal_id


async def _make_ticket(
    session: AsyncSession | AsyncConnection,
    *,
    owner: uuid.UUID,
    module_owner: uuid.UUID,
    status: str = STATUS_IN_REVIEW,
) -> uuid.UUID:
    ticket_id = uuid.uuid4()
    await session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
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
    await session.execute(
        insert(TicketRound).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=1,
            state="running",
            base_commit="b" * 40,
            branch=f"forgepilot/{ticket_id.hex[:8]}",
            pr_id=None,
        )
    )
    return ticket_id


async def _make_verification(
    session: AsyncSession | AsyncConnection,
    *,
    ticket_id: uuid.UUID,
    overall: str = "PASS",
) -> uuid.UUID:
    result_id = uuid.uuid4()
    await session.execute(
        insert(VerificationResult).values(
            id=result_id,
            ticket_id=ticket_id,
            round_no=1,
            commit_sha="a" * 40,
            overall=overall,
            must_pass=[],
            regression=[],
            uncovered=[],
            run_ids=[],
            source="forgepilot",
        )
    )
    return result_id


async def _make_pr(
    session: AsyncSession | AsyncConnection,
    *,
    ticket_id: uuid.UUID,
    state: str = "open",
    merge_state: str = MERGE_NOT_STARTED,
    external_merge: bool = False,
) -> uuid.UUID:
    pr_id = uuid.uuid4()
    await session.execute(
        insert(Pr).values(
            id=pr_id,
            ticket_id=ticket_id,
            round_no=1,
            pr_no=f"{pr_id.hex[:8]}",
            repo="org/repo",
            branch=f"forgepilot/{ticket_id.hex[:8]}",
            base_commit="b" * 40,
            head_commit="c" * 40,
            state=state,
            merge_state=merge_state,
            merged_by=None,
            merged_at=None,
            external_merge=external_merge,
            merge_error=None,
        )
    )
    return pr_id


async def _ticket_status(session: AsyncSession | AsyncConnection, ticket_id: uuid.UUID) -> str:
    row = (await session.execute(select(Ticket.status).where(Ticket.id == ticket_id))).one()
    return row[0]


async def _pr_row(session: AsyncSession | AsyncConnection, pr_id: uuid.UUID) -> Pr:
    """取一条 PR。

    ``AsyncSession.execute`` 会把实体还原成对象，``AsyncConnection.execute``
    不会（只给列）—— 后者要自己开一个 session。
    """
    if isinstance(session, AsyncSession):
        return (await session.execute(select(Pr).where(Pr.id == pr_id))).scalar_one()
    factory = async_sessionmaker(bind=session, expire_on_commit=False)
    async with factory() as inner:
        return (await inner.execute(select(Pr).where(Pr.id == pr_id))).scalar_one()


async def _events_of(
    session: AsyncSession | AsyncConnection, *, event_type: str, aggregate_id: str
) -> list[OutboxEvent]:
    """取某条聚合上的事件。

    与 :func:`_pr_row` 同理：``AsyncConnection`` 不会把实体还原成对象。
    """
    query = select(OutboxEvent).where(
        OutboxEvent.type == event_type,
        OutboxEvent.aggregate_id == aggregate_id,
    )
    if isinstance(session, AsyncSession):
        rows = (await session.execute(query)).scalars()
        return list(rows.all())
    factory = async_sessionmaker(bind=session, expire_on_commit=False)
    async with factory() as inner:
        rows = (await inner.execute(query)).scalars()
        return list(rows.all())


def _context(principal_id: uuid.UUID) -> Any:
    from forgepilot.domain.authz.capabilities import PrincipalContext

    return PrincipalContext(id=principal_id, groups=(), active=True)


# ---------------------------------------------------------------------------
# 验收标准 1：子状态机的合法流转与非法流转
# ---------------------------------------------------------------------------
def test_merge_state_machine_legal_transitions() -> None:
    assert next_merge_state(MERGE_NOT_STARTED, MERGE_EVENT_START) == MERGE_MERGING
    assert next_merge_state(MERGE_MERGING, MERGE_EVENT_SUCCEED) == MERGE_MERGED
    assert next_merge_state(MERGE_MERGING, MERGE_EVENT_FAIL) == MERGE_FAILED


def test_merge_state_machine_rejects_illegal_transitions() -> None:
    """「未开始 → 已合入」这种跳步必须被拒绝。"""
    for current, event in (
        (MERGE_NOT_STARTED, MERGE_EVENT_SUCCEED),
        (MERGE_NOT_STARTED, MERGE_EVENT_FAIL),
        (MERGE_MERGING, MERGE_EVENT_START),
        (MERGE_MERGED, MERGE_EVENT_START),
        (MERGE_MERGED, MERGE_EVENT_SUCCEED),
        (MERGE_FAILED, MERGE_EVENT_SUCCEED),
    ):
        with pytest.raises(MergeStateError):
            next_merge_state(current, event)


# ---------------------------------------------------------------------------
# 验收标准 7：异步受理
# ---------------------------------------------------------------------------
async def test_request_merge_is_async_acceptance(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module_owner=module_owner)
    await _make_verification(db_session, ticket_id=ticket_id)
    pr_id = await _make_pr(db_session, ticket_id=ticket_id)

    accepted = await MergeService(db_session).request_merge(
        pr_id=pr_id, principal=_context(module_owner)
    )

    assert accepted.merge_state == MERGE_MERGING
    assert accepted.accepted_by == module_owner
    assert accepted.pr_id == pr_id
    # 受理**不**等合入跑完：工单状态不动，PR 只是被推到「合并中」
    assert await _ticket_status(db_session, ticket_id) == STATUS_IN_REVIEW
    pr = await _pr_row(db_session, pr_id)
    assert pr.merge_state == MERGE_MERGING
    assert pr.state == "open"

    events = await _events_of(db_session, event_type=PR_MERGE_REQUESTED, aggregate_id=str(pr_id))
    assert len(events) == 1
    assert events[0].payload["pr_id"] == str(pr_id)


async def test_request_merge_gate_rejects_non_owner(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    stranger = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module_owner=module_owner)
    await _make_verification(db_session, ticket_id=ticket_id)
    pr_id = await _make_pr(db_session, ticket_id=ticket_id)

    with pytest.raises(DomainError) as exc_info:
        await MergeService(db_session).request_merge(pr_id=pr_id, principal=_context(stranger))
    assert exc_info.value.error_code == "FORBIDDEN_NOT_OWNER"
    assert exc_info.value.http_status == 403


async def test_request_merge_gate_rejects_without_pass_verification(
    db_session: AsyncSession,
) -> None:
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module_owner=module_owner)
    await _make_verification(db_session, ticket_id=ticket_id, overall="FAIL")
    pr_id = await _make_pr(db_session, ticket_id=ticket_id)

    with pytest.raises(DomainError) as exc_info:
        await MergeService(db_session).request_merge(pr_id=pr_id, principal=_context(module_owner))
    assert exc_info.value.error_code == "VERIFICATION_NOT_PASSED"
    assert exc_info.value.http_status == 422


# ---------------------------------------------------------------------------
# 验收标准 2/6：执行成功与失败
# ---------------------------------------------------------------------------
async def test_execute_merges_and_completes_ticket(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module_owner=module_owner)
    await _make_verification(db_session, ticket_id=ticket_id)
    pr_id = await _make_pr(db_session, ticket_id=ticket_id)

    service = MergeService(db_session)
    await service.request_merge(pr_id=pr_id, principal=_context(module_owner))

    git = _FakeGit()
    outcome = await service.execute(pr_id=pr_id, git=git, merged_by=module_owner)

    assert outcome.succeeded
    assert outcome.external is False
    assert git.merge_calls == [
        {"project": "org/repo", "pr_no": (await _pr_row(db_session, pr_id)).pr_no}
    ]
    assert await _ticket_status(db_session, ticket_id) == STATUS_DONE

    events = await _events_of(db_session, event_type=PR_MERGED, aggregate_id=str(pr_id))
    assert len(events) == 1
    assert events[0].payload["external"] is False


async def test_execute_failure_keeps_ticket_and_allows_retry(db_session: AsyncSession) -> None:
    """合入失败：回执标红、工单不置为已完成、可重试。"""
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module_owner=module_owner)
    await _make_verification(db_session, ticket_id=ticket_id)
    pr_id = await _make_pr(db_session, ticket_id=ticket_id)

    service = MergeService(db_session)
    await service.request_merge(pr_id=pr_id, principal=_context(module_owner))

    outcome = await service.execute(pr_id=pr_id, git=_FakeGit(fail_merge=True))

    assert outcome.succeeded is False
    assert outcome.merge_state == MERGE_FAILED
    assert outcome.error is not None
    pr = await _pr_row(db_session, pr_id)
    assert pr.merge_state == MERGE_FAILED
    assert pr.merge_error is not None, "失败原因要落库（回执标红）"
    assert await _ticket_status(db_session, ticket_id) == STATUS_IN_REVIEW, "失败不得置为已完成"

    failed_events = await _events_of(
        db_session, event_type=PR_MERGE_FAILED, aggregate_id=str(pr_id)
    )
    assert len(failed_events) == 1

    # 可重试：「合并失败」不触发「禁止重复合入」
    accepted = await service.request_merge(pr_id=pr_id, principal=_context(module_owner))
    assert accepted.merge_state == MERGE_MERGING


# ---------------------------------------------------------------------------
# 验收标准 3：「合并失败」与「已合入」的区分
# ---------------------------------------------------------------------------
async def test_merged_pr_blocks_repeat_merge(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module_owner=module_owner)
    await _make_verification(db_session, ticket_id=ticket_id)
    pr_id = await _make_pr(db_session, ticket_id=ticket_id, merge_state=MERGE_MERGED)

    with pytest.raises(DomainError) as exc_info:
        await MergeService(db_session).request_merge(pr_id=pr_id, principal=_context(module_owner))
    assert exc_info.value.error_code == "PR_NOT_MERGEABLE"
    assert exc_info.value.http_status == 409


# ---------------------------------------------------------------------------
# 验收标准 4/5/6：外部合入回读
# ---------------------------------------------------------------------------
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


async def test_sync_merge_status_writes_back_external_merge(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    module_owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner, module_owner=module_owner)
    await _make_verification(db_connection, ticket_id=ticket_id)
    pr_id = await _make_pr(db_connection, ticket_id=ticket_id)

    headers = {
        "Authorization": f"Bearer {issue_token(module_owner).token}",
        "Idempotency-Key": str(uuid.uuid4()),
    }
    response = await client.post(
        f"/api/v1/prs/{pr_id}/sync-merge-status",
        json={"state": "merged", "merged_by": str(owner)},
        headers=headers,
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["external"] is True
    assert data["merge_state"] == MERGE_MERGED

    pr = await _pr_row(db_connection, pr_id)
    assert pr.external_merge is True
    assert pr.merge_state == MERGE_MERGED
    assert await _ticket_status(db_connection, ticket_id) == STATUS_DONE

    events = await _events_of(db_connection, event_type=PR_MERGED, aggregate_id=str(pr_id))
    assert len(events) == 1
    assert events[0].payload["external"] is True


async def test_after_external_merge_ticket_shows_no_merge_action(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """外部合入后：详情不再显示可合入动作，request_changes 被拒绝。

    用**同一个人**当负责人与模块 owner —— ``can_view`` 只认负责人 / 代理人
    （design §3.1.2），模块 owner 单看这张单是 404；只有他同时是负责人时，
    ``request_changes`` 的拒绝才落在**状态**上（409）而不是权限上（403）。
    """
    module_owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=module_owner, module_owner=module_owner)
    await _make_verification(db_connection, ticket_id=ticket_id)
    pr_id = await _make_pr(db_connection, ticket_id=ticket_id)

    headers = {
        "Authorization": f"Bearer {issue_token(module_owner).token}",
        "Idempotency-Key": str(uuid.uuid4()),
    }
    await client.post(
        f"/api/v1/prs/{pr_id}/sync-merge-status",
        json={"state": "merged"},
        headers=headers,
    )

    detail = await client.get(f"/api/v1/tickets/{ticket_id}", headers=headers)
    assert detail.status_code == 200
    allowed = detail.json()["data"]["allowed_commands"]
    assert "merge" not in allowed
    assert "request_changes" not in allowed

    command = await client.post(
        f"/api/v1/tickets/{ticket_id}/commands",
        json={"command": "request_changes", "params": {}},
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert command.status_code == 409
    assert command.json()["error"]["code"] == "TICKET_STATE_INVALID"


# ---------------------------------------------------------------------------
# 验收标准 8：后台任务不得自动触发合入
# ---------------------------------------------------------------------------
def test_background_worker_never_triggers_merge() -> None:
    """X4：后台任务只能**读**平台状态，绝不发起合入。"""
    worker = SRC_ROOT / "workers" / "merge_sync.py"
    text = worker.read_text(encoding="utf-8")
    # 只看**调用**（带括号），docstring 里提到名字不算
    assert not re.search(r"merge_pull_request\s*\(", text), "后台任务不得调用 merge_pull_request"
    assert re.search(r"get_pull_request\s*\(", text), "后台任务应当读平台侧状态"


def test_no_background_module_calls_merge() -> None:
    offenders: list[str] = []
    for path in SRC_ROOT.rglob("*.py"):
        relative = path.relative_to(SRC_ROOT).as_posix()
        if not relative.startswith(("workers/", "host/", "orchestration/")):
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"\bmerge_pull_request\s*\(", text):
            offenders.append(relative)
    assert offenders == [], f"后台模块发起了合入：{offenders}"


async def test_merge_sync_worker_only_reads(db_session: AsyncSession) -> None:
    """回读作业只读平台状态；发现外部合入就回写。"""
    from forgepilot.workers import merge_sync

    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, module_owner=module_owner)
    await _make_verification(db_session, ticket_id=ticket_id)
    await _make_pr(db_session, ticket_id=ticket_id, merge_state=MERGE_MERGING)

    git = _FakeGit(state="merged")
    outcomes = await merge_sync.sync_once(db_session, git)

    assert len(outcomes) == 1
    assert outcomes[0].succeeded
    assert outcomes[0].external is True
    assert git.merge_calls == [], "回读作业不得发起合入"
    assert git.read_calls, "回读作业应当读平台状态"
    assert await _ticket_status(db_session, ticket_id) == STATUS_DONE
