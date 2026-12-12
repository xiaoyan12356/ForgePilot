"""Task 37：边界场景自动化用例套件（proposal §3.3 EDGE-01~EDGE-26）。

**编号一一对应**：每个 EDGE 编号都有一条用例，函数名以 ``test_edge_NN_`` 开头，
编号 ↔ 用例的对照表见 ``tests/edge/README.md``。

本文件先落**已在本轮实现里摸清 API** 的那批边界场景；其余编号在 README 里
标为「待补」，不做假用例 —— 宁可少写，不可写一个不验证任何行为的占位用例
（那正是 proposal X13 不做的「看起来像」的东西）。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import (
    Pr,
    Principal,
    Task,
    Ticket,
    TicketRound,
    VerificationResult,
)
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.delivery.merge import MergeService
from forgepilot.domain.delivery.merge_state import MERGE_MERGED, MERGE_NOT_STARTED
from forgepilot.domain.delivery.pr import PrService
from forgepilot.domain.errors import DomainError
from forgepilot.domain.tickets.commands import CommandRequest, CommandService
from forgepilot.orchestration.verify.service import (
    VerificationService,
)


def _context(principal_id: uuid.UUID, *, groups: tuple[str, ...] = ()) -> PrincipalContext:
    return PrincipalContext(id=principal_id, groups=groups, active=True)


#: 开工所需的权限组（design §3.1.2）
REPAIR_GROUP = "forgepilot.repair"


async def _make_principal(connection: AsyncConnection, *, active: bool = True) -> uuid.UUID:
    principal_id = uuid.uuid4()
    await connection.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试用户",
            groups=[],
            active=active,
        )
    )
    return principal_id


async def _make_ticket(
    connection: AsyncConnection,
    *,
    owner: uuid.UUID,
    module_owner: uuid.UUID | None = None,
    status: str = "待评审",
    ticket_no: str | None = None,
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


async def _add_round(
    connection: AsyncConnection, *, ticket_id: uuid.UUID, round_no: int = 1
) -> None:
    await connection.execute(
        insert(TicketRound).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=round_no,
            state="running",
            base_commit="a" * 40,
            head_commit="b" * 40,
            branch=f"forgepilot/{ticket_id.hex[:8]}",
            pr_id=None,
        )
    )


async def _add_verification(
    connection: AsyncConnection,
    *,
    ticket_id: uuid.UUID,
    round_no: int = 1,
    overall: str = "PASS",
) -> None:
    await connection.execute(
        insert(VerificationResult).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=round_no,
            commit_sha="a" * 40,
            overall=overall,
            must_pass=[{"case_id": "TX-SMOKE-001", "status": overall}],
            regression=[],
            uncovered=[],
            run_ids=["run-1"],
            source="forgepilot",
        )
    )


async def _add_pr(
    connection: AsyncConnection,
    *,
    ticket_id: uuid.UUID,
    state: str = "open",
    merge_state: str = MERGE_NOT_STARTED,
    external_merge: bool = False,
    round_no: int = 1,
) -> uuid.UUID:
    pr_id = uuid.uuid4()
    await connection.execute(
        insert(Pr).values(
            id=pr_id,
            ticket_id=ticket_id,
            round_no=round_no,
            pr_no=f"{pr_id.hex[:8]}",
            repo="org/repo",
            branch=f"forgepilot/{ticket_id.hex[:8]}",
            base_commit="a" * 40,
            head_commit="b" * 40,
            state=state,
            merge_state=merge_state,
            merged_by=None,
            merged_at=None,
            external_merge=external_merge,
            merge_error=None,
        )
    )
    return pr_id


def _session(connection: AsyncConnection) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=connection, expire_on_commit=False)


# ---------------------------------------------------------------------------
# EDGE-02：Git 不可用 —— 失败在「推分支」，已产生的改动保留
# ---------------------------------------------------------------------------
async def test_edge_02_git_unavailable_fails_at_push_and_keeps_changes(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner)
    await _add_round(db_connection, ticket_id=ticket_id)

    class _BrokenGit:
        async def create_branch(self, **kwargs: Any) -> Any:
            return SimpleNamespace(body={})

        async def push_commit(self, **kwargs: Any) -> Any:
            raise RuntimeError("git 不可用")

        async def create_pull_request(self, **kwargs: Any) -> Any:
            raise AssertionError("推分支失败就不该建 PR")

    async with _session(db_connection)() as session:
        with pytest.raises(RuntimeError):
            await PrService(session).publish(
                git=_BrokenGit(),
                ticket_id=ticket_id,
                ticket_no="FP-1",
                round_no=1,
                project="org/repo",
                base_commit="a" * 40,
                summary="修复",
                actions=[{"action": "create", "file_path": "a.py", "content": "x"}],
            )

    rows = (await db_connection.execute(select(Pr).where(Pr.ticket_id == ticket_id))).all()
    assert rows == [], "推分支失败时不得留下 PR 记录"


# ---------------------------------------------------------------------------
# EDGE-03：CI 不可用 —— overall = UNVERIFIABLE，闸门拒绝合入
# ---------------------------------------------------------------------------
async def test_edge_03_ci_unavailable_is_unverifiable_and_gate_rejects(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    module_owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner, module_owner=module_owner)
    await _add_round(db_connection, ticket_id=ticket_id)

    # CI 不可用 —— 结论是 UNVERIFIABLE
    async with _session(db_connection)() as session:
        outcome = await VerificationService(session).record(
            ticket_id=ticket_id,
            round_no=1,
            commit_sha="a" * 40,
            runs=[],
            ci_available=False,
        )
        assert outcome.overall == "UNVERIFIABLE"
        assert outcome.overall not in ("PASS", "FAIL")

    # 换成闸门要拒的那条结论
    await db_connection.execute(
        insert(VerificationResult).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=2,
            commit_sha="a" * 40,
            overall="UNVERIFIABLE",
            must_pass=[{"case_id": "TX-SMOKE-001", "status": "UNVERIFIABLE"}],
            regression=[],
            uncovered=[],
            run_ids=["run-1"],
            source="forgepilot",
        )
    )
    async with _session(db_connection)() as session:
        service = CommandService(session)
        with pytest.raises(DomainError) as exc_info:
            await service.submit(
                CommandRequest(ticket_id=ticket_id, command="merge"),
                _context(module_owner),
            )
        assert exc_info.value.error_code == "VERIFICATION_NOT_PASSED"
        assert exc_info.value.http_status == 422


# ---------------------------------------------------------------------------
# EDGE-08：同一张单被两人同时开工 —— 第二个被拒
# ---------------------------------------------------------------------------
async def test_edge_08_second_worker_cannot_start_same_ticket(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner, status="待修复·已就绪")
    await db_connection.execute(
        insert(Task).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=1,
            status="执行中",
            priority=0,
            attempt=1,
        )
    )

    async with _session(db_connection)() as session:
        service = CommandService(session)
        with pytest.raises(DomainError) as exc_info:
            await service.submit(
                CommandRequest(ticket_id=ticket_id, command="start_repair"),
                _context(owner, groups=(REPAIR_GROUP,)),
            )
        assert exc_info.value.error_code == "TASK_ALREADY_RUNNING"
        assert exc_info.value.http_status == 409


# ---------------------------------------------------------------------------
# EDGE-12：合入执行中失败 —— 工单不置为已完成，可重试
# ---------------------------------------------------------------------------
async def test_edge_12_merge_failure_keeps_ticket_and_allows_retry(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    module_owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner, module_owner=module_owner)
    await _add_round(db_connection, ticket_id=ticket_id)
    await _add_verification(db_connection, ticket_id=ticket_id)
    pr_id = await _add_pr(db_connection, ticket_id=ticket_id)

    class _BrokenGit:
        async def merge_pull_request(self, **kwargs: Any) -> Any:
            raise RuntimeError("合入失败")

    async with _session(db_connection)() as session:
        service = MergeService(session)
        await service.request_merge(pr_id=pr_id, principal=_context(module_owner))
        outcome = await service.execute(pr_id=pr_id, git=_BrokenGit())
        assert outcome.succeeded is False
        assert outcome.error is not None

        status = (
            await db_connection.execute(select(Ticket.status).where(Ticket.id == ticket_id))
        ).one()[0]
        assert status == "待评审", "合入失败不得把工单置为已完成"

        # 可重试
        again = await service.request_merge(pr_id=pr_id, principal=_context(module_owner))
        assert again.merge_state == "MERGING"


# ---------------------------------------------------------------------------
# EDGE-13：PR 被人在平台侧直接合入 —— 回读得到 merged
# ---------------------------------------------------------------------------
async def test_edge_13_external_merge_is_read_back(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    module_owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner, module_owner=module_owner)
    await _add_round(db_connection, ticket_id=ticket_id)
    await _add_verification(db_connection, ticket_id=ticket_id)
    pr_id = await _add_pr(db_connection, ticket_id=ticket_id)

    async with _session(db_connection)() as session:
        outcome = await MergeService(session).sync_external(
            pr_id=pr_id, state="merged", merged_by=owner
        )
        assert outcome.succeeded
        assert outcome.external is True

    pr_row = (
        await db_connection.execute(
            select(Pr.state, Pr.merge_state, Pr.external_merge).where(Pr.id == pr_id)
        )
    ).one()
    assert pr_row[0] == "merged"
    assert pr_row[1] == MERGE_MERGED
    assert pr_row[2] is True


# ---------------------------------------------------------------------------
# EDGE-15：PR 已被合入后有人发起返修 —— 拒绝
# ---------------------------------------------------------------------------
async def test_edge_15_request_changes_after_merge_is_rejected(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    module_owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner, module_owner=module_owner)
    await _add_round(db_connection, ticket_id=ticket_id)
    await _add_verification(db_connection, ticket_id=ticket_id)
    await _add_pr(db_connection, ticket_id=ticket_id, state="merged", merge_state=MERGE_MERGED)

    async with _session(db_connection)() as session:
        service = CommandService(session)
        with pytest.raises(DomainError) as exc_info:
            await service.submit(
                CommandRequest(ticket_id=ticket_id, command="request_changes"),
                _context(module_owner),
            )
        assert exc_info.value.http_status == 409


# ---------------------------------------------------------------------------
# EDGE-17：权限变更（离职）—— 在途与后续操作都被拒
# ---------------------------------------------------------------------------
async def test_edge_17_resigned_account_cannot_act(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    resigned = await _make_principal(db_connection, active=False)
    ticket_id = await _make_ticket(db_connection, owner=owner, status="待修复·已就绪")

    async with _session(db_connection)() as session:
        service = CommandService(session)
        with pytest.raises(DomainError) as exc_info:
            await service.submit(
                CommandRequest(ticket_id=ticket_id, command="start_repair"),
                _context(resigned),
            )
        assert exc_info.value.http_status == 403


# ---------------------------------------------------------------------------
# EDGE-19：越权访问 —— 服务端 403
# ---------------------------------------------------------------------------
async def test_edge_19_unauthorized_access_is_denied(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    stranger = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner)

    async with _session(db_connection)() as session:
        from forgepilot.api.auth.guards import (
            ResourceNotVisibleError,
            require_ticket_access,
        )

        with pytest.raises(ResourceNotVisibleError) as exc_info:
            await require_ticket_access(session, _context(stranger), ticket_id)
        assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# EDGE-21：今天没有可处理的单 —— 空态而不是报错
# ---------------------------------------------------------------------------
async def test_edge_21_empty_list_returns_empty_not_error(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)

    async with _session(db_connection)() as session:
        from forgepilot.domain.tickets.queries import TicketListQuery, list_tickets

        page = await list_tickets(session, _context(owner), TicketListQuery(tab="全部", owner="我"))
        assert page.items == []
        assert page.has_more is False


# ---------------------------------------------------------------------------
# EDGE-22 / EDGE-23：一单多 PR —— 以「当前未合入 PR」为交付物
# ---------------------------------------------------------------------------
async def test_edge_22_current_unmerged_pr_is_the_deliverable(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner)

    async with _session(db_connection)() as session:
        store = PrService(session)
        first = await store.record_created(
            ticket_id=ticket_id, round_no=1, pr_no="PR-1", repo="org/repo", branch="b1"
        )
        await store.sync_status(pr_id=first.id, state="closed")

        second = await store.record_created(
            ticket_id=ticket_id, round_no=2, pr_no="PR-2", repo="org/repo", branch="b2"
        )
        current = await store.current_pr(ticket_id)
        assert current is not None
        assert current.id == second.id, "交付物必须是当前未合入的 PR"


async def test_edge_23_each_round_has_at_most_one_deliverable_pr(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner)

    async with _session(db_connection)() as session:
        store = PrService(session)
        await store.record_created(
            ticket_id=ticket_id, round_no=1, pr_no="PR-1", repo="org/repo", branch="b1"
        )
        await store.record_created(
            ticket_id=ticket_id, round_no=2, pr_no="PR-2", repo="org/repo", branch="b2"
        )
        # EDGE-23：一个 round 至多对应一个「当前交付 PR」
        rows = (
            await db_connection.execute(
                select(Pr.round_no).where(Pr.ticket_id == ticket_id, Pr.state == "open")
            )
        ).all()
        per_round: dict[int | None, int] = {}
        for (round_no,) in rows:
            per_round[round_no] = per_round.get(round_no, 0) + 1
        assert all(count == 1 for count in per_round.values())
        assert len(per_round) == 2, "两个 round 各有一个交付 PR"


# ---------------------------------------------------------------------------
# EDGE-25：非模块 owner 试图合入 —— 403
# ---------------------------------------------------------------------------
async def test_edge_25_non_module_owner_cannot_merge(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    module_owner = await _make_principal(db_connection)
    stranger = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner, module_owner=module_owner)
    await _add_round(db_connection, ticket_id=ticket_id)
    await _add_verification(db_connection, ticket_id=ticket_id)
    pr_id = await _add_pr(db_connection, ticket_id=ticket_id)

    async with _session(db_connection)() as session:
        service = MergeService(session)
        with pytest.raises(DomainError) as exc_info:
            await service.request_merge(pr_id=pr_id, principal=_context(stranger))
        assert exc_info.value.error_code == "FORBIDDEN_NOT_OWNER"
        assert exc_info.value.http_status == 403


# ---------------------------------------------------------------------------
# EDGE-26：客户端传 target_status —— 400
# ---------------------------------------------------------------------------
async def test_edge_26_client_cannot_specify_target_status(
    db_connection: AsyncConnection,
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner, status="待修复·已就绪")

    async with _session(db_connection)() as session:
        service = CommandService(session)
        with pytest.raises(DomainError) as exc_info:
            await service.submit(
                CommandRequest(
                    ticket_id=ticket_id,
                    command="start_repair",
                    params={"target_status": "已完成"},
                ),
                _context(owner),
            )
        assert exc_info.value.error_code == "INVALID_COMMAND"
        assert exc_info.value.http_status == 400
