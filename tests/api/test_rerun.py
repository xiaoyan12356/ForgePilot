"""Task 26 验收：仅重跑验证接口。

对应 tasks-v1.md「Task 26」的 6 条验收标准：

1. ``POST /tickets/{id}/rounds/{round}/rerun`` 后 ``verification_results.commit_sha`` 不变
2. 重跑后 ``ticket_rounds.head_commit`` 不变，仓库 HEAD commit 不变
3. 重跑期间不产生新 commit，不新增 round
4. 沙箱写审计日志中该次运行**无文件写操作**
5. 该接口不在命令集内，重跑不改变工单状态
6. 重跑后 ``verification_results`` 仍满足 ``UNIQUE(ticket_id, round_no)``（就地更新，不新增行）
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import (
    Principal,
    Ticket,
    TicketRound,
    VerificationResult,
)
from forgepilot.api.app import create_app
from forgepilot.api.auth.tokens import TOKEN_SECRET_ENV, issue_token
from forgepilot.domain.tickets.transitions import COMMANDS
from forgepilot.host.sandbox.audit import SandboxAuditLog
from forgepilot.orchestration.verify.service import (
    CASE_FAIL,
    CASE_PASS,
    RecordedCase,
    RecordedRun,
    RerunResult,
    VerificationService,
)

COMMIT_SHA = "a" * 40
OTHER_SHA = "b" * 40


@pytest.fixture(autouse=True)
def _token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_SECRET_ENV, "test-secret-not-a-real-key")


class _FakeRunner:
    """假的重跑执行端。

    记录沙箱写审计日志 —— AC-14 断言的「本次运行无文件写操作」查的就是它。
    """

    def __init__(
        self,
        *,
        commit_sha: str = COMMIT_SHA,
        head_commit: str = COMMIT_SHA,
        wrote_files: bool = False,
        status: str = CASE_PASS,
    ) -> None:
        self.commit_sha = commit_sha
        self.head_commit = head_commit
        self.wrote_files = wrote_files
        self.status = status
        self.audit = SandboxAuditLog()
        self.run_id = uuid.uuid4()
        self.calls: list[dict[str, Any]] = []

    async def rerun_fixed_cases(
        self,
        *,
        repo: str,
        branch: str,
        commit_sha: str,
        cases: tuple[str, ...],
    ) -> RerunResult:
        self.calls.append(
            {"repo": repo, "branch": branch, "commit_sha": commit_sha, "cases": cases}
        )
        if self.wrote_files:
            self.audit.record(
                run_id=self.run_id,
                path="src/app.py",
                operation="modify",
                bytes_written=12,
            )
        return RerunResult(
            commit_sha=self.commit_sha,
            head_commit=self.head_commit,
            wrote_files=self.wrote_files or self.audit.has_writes(self.run_id),
            runs=(
                RecordedRun(
                    run_id=str(self.run_id),
                    kind="must_pass",
                    cases=tuple(
                        RecordedCase(case_id=case_id, status=self.status) for case_id in cases
                    ),
                ),
            ),
        )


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


async def _make_ticket_and_round(
    session: AsyncSession | AsyncConnection,
    *,
    owner: uuid.UUID,
) -> tuple[uuid.UUID, int]:
    ticket_id = uuid.uuid4()
    await session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="测试工单",
            module="交易",
            status="待评审",
            owner_principal_id=owner,
            triage_state="ready",
            triage_gaps=[],
            current_round=1,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            must_pass_case_ids=["TX-SMOKE-001", "TX-REPRO-001"],
            target_repo="org/repo",
            version=1,
        )
    )
    await session.execute(
        insert(TicketRound).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=1,
            state="running",
            base_commit=COMMIT_SHA,
            head_commit=COMMIT_SHA,
            branch=f"forgepilot/{ticket_id.hex[:8]}",
            pr_id=None,
        )
    )
    return ticket_id, 1


async def _seed_verification(
    connection: AsyncConnection,
    *,
    ticket_id: uuid.UUID,
    round_no: int,
    status: str = CASE_PASS,
) -> uuid.UUID:
    """先落一条验证结论（用真实的验证服务，保证口径一致）。"""
    factory = async_sessionmaker(bind=connection, expire_on_commit=False)
    async with factory() as session:
        outcome = await VerificationService(session).record(
            ticket_id=ticket_id,
            round_no=round_no,
            commit_sha=COMMIT_SHA,
            runs=[
                RecordedRun(
                    run_id="seed-run",
                    kind="must_pass",
                    cases=(
                        RecordedCase(case_id="TX-SMOKE-001", status=status),
                        RecordedCase(case_id="TX-REPRO-001", status=status),
                    ),
                ),
            ],
        )
    return outcome.ticket_id


@pytest.fixture
async def client(
    db_connection: AsyncConnection, runner: _FakeRunner
) -> AsyncIterator[httpx.AsyncClient]:
    async with _make_client(db_connection, runner) as http_client:
        yield http_client


def _make_client(db_connection: AsyncConnection, runner: _FakeRunner) -> httpx.AsyncClient:
    factory = async_sessionmaker(
        bind=db_connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    app = create_app(session_factory=factory, verification_runner=runner)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
def runner() -> _FakeRunner:
    return _FakeRunner()


def _auth(principal_id: uuid.UUID) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {issue_token(principal_id).token}",
        "Idempotency-Key": str(uuid.uuid4()),
    }


async def _rows(connection: AsyncConnection, ticket_id: uuid.UUID) -> list[VerificationResult]:
    factory = async_sessionmaker(bind=connection, expire_on_commit=False)
    async with factory() as inner:
        return list(
            (
                await inner.execute(
                    select(VerificationResult).where(VerificationResult.ticket_id == ticket_id)
                )
            )
            .scalars()
            .all()
        )


async def _round_row(
    connection: AsyncConnection, ticket_id: uuid.UUID, round_no: int
) -> TicketRound:
    factory = async_sessionmaker(bind=connection, expire_on_commit=False)
    async with factory() as inner:
        return (
            await inner.execute(
                select(TicketRound).where(
                    TicketRound.ticket_id == ticket_id,
                    TicketRound.round_no == round_no,
                )
            )
        ).scalar_one()


# ---------------------------------------------------------------------------
# 验收标准 1/2/3/6：重跑不变量
# ---------------------------------------------------------------------------
async def test_rerun_updates_verification_in_place(
    client: httpx.AsyncClient, db_connection: AsyncConnection, runner: _FakeRunner
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id, round_no = await _make_ticket_and_round(db_connection, owner=owner)
    await _seed_verification(db_connection, ticket_id=ticket_id, round_no=round_no)

    before = await _rows(db_connection, ticket_id)
    assert len(before) == 1
    before_row = before[0]

    response = await client.post(
        f"/api/v1/tickets/{ticket_id}/rounds/{round_no}/rerun", headers=_auth(owner)
    )
    assert response.status_code == 200

    after = await _rows(db_connection, ticket_id)
    # 验收标准 6：就地更新，不新增行（UNIQUE(ticket_id, round_no) 仍成立）
    assert len(after) == 1
    assert after[0].id == before_row.id
    # 验收标准 1：commit_sha 不变
    assert after[0].commit_sha == before_row.commit_sha == COMMIT_SHA
    # 验收标准 2：round 的 head_commit 不变
    round_row = await _round_row(db_connection, ticket_id, round_no)
    assert round_row.head_commit == COMMIT_SHA
    # 验收标准 3：不新增 round
    assert round_row.round_no == round_no


async def test_rerun_does_not_change_ticket_status_or_round_count(
    client: httpx.AsyncClient, db_connection: AsyncConnection, runner: _FakeRunner
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id, round_no = await _make_ticket_and_round(db_connection, owner=owner)
    await _seed_verification(db_connection, ticket_id=ticket_id, round_no=round_no)

    factory = async_sessionmaker(bind=db_connection, expire_on_commit=False)

    async def _counts() -> tuple[str, int, int]:
        async with factory() as inner:
            status = (
                await inner.execute(select(Ticket.status).where(Ticket.id == ticket_id))
            ).one()[0]
            current_round = (
                await inner.execute(select(Ticket.current_round).where(Ticket.id == ticket_id))
            ).one()[0]
            rounds = len(
                (
                    await inner.execute(
                        select(TicketRound.id).where(TicketRound.ticket_id == ticket_id)
                    )
                ).all()
            )
        return status, current_round, rounds

    before = await _counts()
    await client.post(f"/api/v1/tickets/{ticket_id}/rounds/{round_no}/rerun", headers=_auth(owner))
    after = await _counts()

    # 验收标准 3/5：不产生新 round、不改变工单状态
    assert after == before


async def test_rerun_has_no_file_writes(
    client: httpx.AsyncClient, db_connection: AsyncConnection, runner: _FakeRunner
) -> None:
    """验收标准 4：沙箱写审计日志里本次运行没有写操作。"""
    owner = await _make_principal(db_connection)
    ticket_id, round_no = await _make_ticket_and_round(db_connection, owner=owner)
    await _seed_verification(db_connection, ticket_id=ticket_id, round_no=round_no)

    response = await client.post(
        f"/api/v1/tickets/{ticket_id}/rounds/{round_no}/rerun", headers=_auth(owner)
    )
    assert response.status_code == 200
    assert runner.audit.has_writes(runner.run_id) is False
    assert runner.audit.write_count(runner.run_id) == 0


async def test_rerun_is_not_in_the_command_set() -> None:
    """验收标准 5：重跑不是命令 —— 它不进入命令集，不改工单状态。"""
    assert "rerun" not in COMMANDS
    assert "rerun_verification" not in COMMANDS


async def test_rerun_runs_the_bound_cases(
    client: httpx.AsyncClient, db_connection: AsyncConnection, runner: _FakeRunner
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id, round_no = await _make_ticket_and_round(db_connection, owner=owner)
    await _seed_verification(db_connection, ticket_id=ticket_id, round_no=round_no)

    await client.post(f"/api/v1/tickets/{ticket_id}/rounds/{round_no}/rerun", headers=_auth(owner))
    assert runner.calls
    call = runner.calls[0]
    assert call["commit_sha"] == COMMIT_SHA
    assert set(call["cases"]) == {"TX-SMOKE-001", "TX-REPRO-001"}


async def test_rerun_can_change_the_conclusion(db_connection: AsyncConnection) -> None:
    """重跑后结论可以变（原来是 PASS，重跑挂了 → FAIL），但行还是那一行。"""
    owner = await _make_principal(db_connection)
    ticket_id, round_no = await _make_ticket_and_round(db_connection, owner=owner)
    await _seed_verification(db_connection, ticket_id=ticket_id, round_no=round_no)

    before = await _rows(db_connection, ticket_id)
    assert before[0].overall == "PASS"

    failing = _FakeRunner(status=CASE_FAIL)
    async with _make_client(db_connection, failing) as c:
        response = await c.post(
            f"/api/v1/tickets/{ticket_id}/rounds/{round_no}/rerun", headers=_auth(owner)
        )
    assert response.status_code == 200

    after = await _rows(db_connection, ticket_id)
    assert len(after) == 1
    assert after[0].overall == "FAIL"
    assert after[0].commit_sha == COMMIT_SHA


# ---------------------------------------------------------------------------
# 不变量被破坏时必须拒绝
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("kwargs", "label"),
    [
        ({"commit_sha": OTHER_SHA}, "换了提交"),
        ({"head_commit": OTHER_SHA}, "仓库 HEAD 变了"),
        ({"wrote_files": True}, "写了文件"),
    ],
)
async def test_rerun_rejects_broken_invariants(
    client: httpx.AsyncClient,
    db_connection: AsyncConnection,
    runner: _FakeRunner,
    kwargs: dict[str, Any],
    label: str,
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id, round_no = await _make_ticket_and_round(db_connection, owner=owner)
    await _seed_verification(db_connection, ticket_id=ticket_id, round_no=round_no)

    for key, value in kwargs.items():
        setattr(runner, key, value)

    response = await client.post(
        f"/api/v1/tickets/{ticket_id}/rounds/{round_no}/rerun", headers=_auth(owner)
    )
    assert response.status_code == 409, label
    assert response.json()["error"]["code"] == "RERUN_VIOLATION", label

    # 拒绝之后结论没被动过
    rows = await _rows(db_connection, ticket_id)
    assert len(rows) == 1
    assert rows[0].commit_sha == COMMIT_SHA
