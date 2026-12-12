"""Task 29 验收：PR 产出与回读。

对应 tasks-v1.md「Task 29」的 7 条验收标准：

1. 分支名固定为 ``forgepilot/<ticket_no>``；commit、分支、PR 均带 ticket 号
2. ``ticket_rounds.pr_id`` 可为空；PR 被关闭后下一 round 新建 PR，round 与 PR 为 1:N
3. ``GET /prs/{pr_id}/review`` 返回修前/修后对比、回归结果、覆盖缺口与已锚定意见四部分
4. Git 不可用时失败在「推分支」这一步，已产生的改动保留在沙箱且可重试
5. PR 被人在平台侧直接合入后，平台可回读到 ``merged`` 状态与合入人
6. 一单多 PR 时以「当前未合入 PR」为交付物，历史 PR 归档保留且不参与合入决策
7. 代码中不出现自建仓库 / 对象存储式的代码托管实现（X3）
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
    Opinion,
    Pr,
    Principal,
    Ticket,
    TicketRound,
    VerificationResult,
)
from forgepilot.api.app import create_app
from forgepilot.api.auth.tokens import TOKEN_SECRET_ENV, issue_token
from forgepilot.domain.delivery.pr import (
    MERGE_MERGED,
    PR_CLOSED,
    PR_MERGED,
    SECTION_BEFORE_AFTER,
    SECTION_COVERAGE,
    SECTION_MISSING,
    SECTION_OPINIONS,
    SECTION_PRESENT,
    SECTION_REGRESSION,
    PrService,
    branch_name,
    commit_message,
    pr_title,
)

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "forgepilot"


@pytest.fixture(autouse=True)
def _token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_SECRET_ENV, "test-secret-not-a-real-key")


class _FakeGit:
    """记录调用顺序的假 Git 平台。"""

    def __init__(self, *, fail_at: str | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_at = fail_at
        self._seq = 0

    def _record(self, name: str, kwargs: dict[str, Any]) -> None:
        self.calls.append((name, kwargs))
        if self.fail_at == name:
            raise RuntimeError("git 不可用")

    async def create_branch(self, **kwargs: Any) -> Any:
        self._record("create_branch", kwargs)
        return SimpleNamespace(body={})

    async def push_commit(self, **kwargs: Any) -> Any:
        self._record("push_commit", kwargs)
        return SimpleNamespace(body={})

    async def create_pull_request(self, **kwargs: Any) -> Any:
        self._record("create_pull_request", kwargs)
        # 每次调用给一个新的 PR 号 —— 平台上同一个 repo 的 PR 号不会重复
        self._seq += 1
        return SimpleNamespace(body={"iid": 40 + self._seq, "sha": "d" * 40})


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
    ticket_no: str | None = None,
) -> uuid.UUID:
    ticket_id = uuid.uuid4()
    number = ticket_no or f"FP-{ticket_id.hex[:8]}"
    await session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=number,
            title="测试工单",
            module="交易",
            status="修复中",
            owner_principal_id=owner,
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


async def _make_round(
    session: AsyncSession | AsyncConnection,
    *,
    ticket_id: uuid.UUID,
    round_no: int,
    pr_id: uuid.UUID | None = None,
) -> uuid.UUID:
    round_id = uuid.uuid4()
    await session.execute(
        insert(TicketRound).values(
            id=round_id,
            ticket_id=ticket_id,
            round_no=round_no,
            state="running",
            base_commit="b" * 40,
            branch=f"forgepilot/{ticket_id.hex[:8]}",
            pr_id=pr_id,
        )
    )
    return round_id


# ---------------------------------------------------------------------------
# 验收标准 1：命名一律带 ticket 号
# ---------------------------------------------------------------------------
def test_branch_name_is_fixed() -> None:
    assert branch_name("FP-123") == "forgepilot/FP-123"


def test_commit_and_pr_carry_ticket_no() -> None:
    assert "FP-123" in commit_message("FP-123", "修复空指针")
    assert "FP-123" in pr_title("FP-123", "修复空指针")


async def test_publish_uses_fixed_branch_and_ticket_tagged_names(
    db_session: AsyncSession,
) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner, ticket_no="FP-777")
    await _make_round(db_session, ticket_id=ticket_id, round_no=1)

    git = _FakeGit()
    ref = await PrService(db_session).publish(
        git=git,
        ticket_id=ticket_id,
        ticket_no="FP-777",
        round_no=1,
        project="org/repo",
        base_commit="a" * 40,
        summary="修复空指针",
        actions=[{"action": "create", "file_path": "a.py", "content": "x"}],
    )

    names = [name for name, _ in git.calls]
    assert names == ["create_branch", "push_commit", "create_pull_request"]

    branch_kwargs = git.calls[0][1]
    assert branch_kwargs["branch"] == "forgepilot/FP-777"
    assert "FP-777" in git.calls[1][1]["commit_message"]
    assert "FP-777" in git.calls[2][1]["title"]
    assert ref.branch == "forgepilot/FP-777"
    assert ref.pr_no == "41"


# ---------------------------------------------------------------------------
# 验收标准 2：round 与 PR 的 1:N
# ---------------------------------------------------------------------------
async def test_round_pr_id_is_nullable(db_session: AsyncSession) -> None:
    """round 先开、PR 后建是正常时序 —— ``pr_id`` 必须可空。"""
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner)
    await _make_round(db_session, ticket_id=ticket_id, round_no=1)

    pr_id = (
        await db_session.execute(
            select(TicketRound.pr_id).where(TicketRound.ticket_id == ticket_id)
        )
    ).one()[0]
    assert pr_id is None


async def test_publish_links_pr_to_round(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner)
    await _make_round(db_session, ticket_id=ticket_id, round_no=1)

    ref = await PrService(db_session).publish(
        git=_FakeGit(),
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        project="org/repo",
        base_commit="a" * 40,
        summary="修复",
        actions=[],
    )

    linked = (
        await db_session.execute(
            select(TicketRound.pr_id).where(TicketRound.ticket_id == ticket_id)
        )
    ).one()[0]
    assert linked == ref.id


async def test_new_round_creates_new_pr_after_old_one_closed(db_session: AsyncSession) -> None:
    """PR 被关闭后下一 round 新建 PR —— round 与 PR 是 1:N。"""
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner)
    await _make_round(db_session, ticket_id=ticket_id, round_no=1)
    service = PrService(db_session)

    git = _FakeGit()
    first = await service.publish(
        git=git,
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        project="org/repo",
        base_commit="a" * 40,
        summary="第一轮",
        actions=[],
    )
    await service.sync_status(pr_id=first.id, state=PR_CLOSED)

    await _make_round(db_session, ticket_id=ticket_id, round_no=2)
    second = await service.publish(
        git=git,
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=2,
        project="org/repo",
        base_commit="a" * 40,
        summary="第二轮",
        actions=[],
    )

    assert second.id != first.id
    rows = (await db_session.execute(select(Pr.round_no).where(Pr.ticket_id == ticket_id))).all()
    assert sorted(row[0] for row in rows if row[0] is not None) == [1, 2]


# ---------------------------------------------------------------------------
# 验收标准 6：一单多 PR 时以「当前未合入 PR」为交付物
# ---------------------------------------------------------------------------
async def test_current_pr_is_the_open_one(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner)
    await _make_round(db_session, ticket_id=ticket_id, round_no=1)
    service = PrService(db_session)

    git = _FakeGit()
    closed = await service.publish(
        git=git,
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        project="org/repo",
        base_commit="a" * 40,
        summary="历史",
        actions=[],
    )
    await service.sync_status(pr_id=closed.id, state=PR_CLOSED)

    await _make_round(db_session, ticket_id=ticket_id, round_no=2)
    opened = await service.publish(
        git=git,
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=2,
        project="org/repo",
        base_commit="a" * 40,
        summary="当前",
        actions=[],
    )

    current = await service.current_pr(ticket_id)
    assert current is not None
    assert current.id == opened.id


async def test_closed_pr_is_not_the_deliverable(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner)
    await _make_round(db_session, ticket_id=ticket_id, round_no=1)
    service = PrService(db_session)

    ref = await service.publish(
        git=_FakeGit(),
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        project="org/repo",
        base_commit="a" * 40,
        summary="历史",
        actions=[],
    )
    await service.sync_status(pr_id=ref.id, state=PR_CLOSED)

    assert await service.current_pr(ticket_id) is None


# ---------------------------------------------------------------------------
# 验收标准 5：回读平台侧合入（EDGE-13）
# ---------------------------------------------------------------------------
async def test_sync_status_reads_external_merge(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner)
    await _make_round(db_session, ticket_id=ticket_id, round_no=1)
    service = PrService(db_session)

    ref = await service.publish(
        git=_FakeGit(),
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        project="org/repo",
        base_commit="a" * 40,
        summary="修复",
        actions=[],
    )

    synced = await service.sync_status(
        pr_id=ref.id,
        state=PR_MERGED,
        external_merge=True,
        merged_by=owner,
        merge_state=MERGE_MERGED,
    )
    assert synced.state == PR_MERGED
    assert synced.external_merge is True
    assert synced.merged_by == owner
    assert synced.merge_state == MERGE_MERGED


# ---------------------------------------------------------------------------
# 验收标准 4：Git 不可用时失败在「推分支」，不落 PR 记录
# ---------------------------------------------------------------------------
async def test_git_failure_leaves_no_pr_record(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner)
    await _make_round(db_session, ticket_id=ticket_id, round_no=1)

    with pytest.raises(RuntimeError):
        await PrService(db_session).publish(
            git=_FakeGit(fail_at="push_commit"),
            ticket_id=ticket_id,
            ticket_no="FP-1",
            round_no=1,
            project="org/repo",
            base_commit="a" * 40,
            summary="修复",
            actions=[],
        )

    rows = (await db_session.execute(select(Pr).where(Pr.ticket_id == ticket_id))).all()
    assert rows == [], "推送失败时不应留下 PR 记录"


# ---------------------------------------------------------------------------
# 验收标准 3：PR 导领四部分数据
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


async def test_review_bundle_has_four_sections(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner)
    await _make_round(db_connection, ticket_id=ticket_id, round_no=1)

    service = PrService(async_sessionmaker(bind=db_connection, expire_on_commit=False)())
    ref = await service.publish(
        git=_FakeGit(),
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        project="org/repo",
        base_commit="a" * 40,
        summary="修复",
        actions=[],
    )
    await db_connection.execute(
        insert(Opinion).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=1,
            pr_id=ref.id,
            author_principal_id=owner,
            body="这里要改一下",
            status="DRAFT",
            anchor_type="code_line",
            anchor={"file": "a.py", "line": 3},
        )
    )

    headers = {"Authorization": f"Bearer {issue_token(owner).token}"}
    response = await client.get(f"/api/v1/prs/{ref.id}/review", headers=headers)
    assert response.status_code == 200
    sections = response.json()["data"]["sections"]
    assert set(sections) == {
        SECTION_BEFORE_AFTER,
        SECTION_REGRESSION,
        SECTION_COVERAGE,
        SECTION_OPINIONS,
    }
    assert sections[SECTION_OPINIONS]["state"] == SECTION_PRESENT
    assert sections[SECTION_BEFORE_AFTER]["state"] == SECTION_MISSING


async def test_review_bundle_reports_regression_and_coverage(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """回归结果与覆盖缺口来自本轮的验证结论（design §4.3）。"""
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner)
    await _make_round(db_connection, ticket_id=ticket_id, round_no=1)

    service = PrService(async_sessionmaker(bind=db_connection, expire_on_commit=False)())
    ref = await service.publish(
        git=_FakeGit(),
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        project="org/repo",
        base_commit="a" * 40,
        summary="修复",
        actions=[],
    )
    await db_connection.execute(
        insert(VerificationResult).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=1,
            commit_sha="a" * 40,
            overall="FAIL",
            must_pass=[{"case_id": "TX-SMOKE-001", "status": "FAIL"}],
            regression=[{"case_id": "TX-REGRESSION-001", "status": "FAIL"}],
            uncovered=["TX-COVERAGE-001"],
            run_ids=["run-1"],
            source="forgepilot",
        )
    )

    headers = {"Authorization": f"Bearer {issue_token(owner).token}"}
    response = await client.get(f"/api/v1/prs/{ref.id}/review", headers=headers)
    assert response.status_code == 200
    sections = response.json()["data"]["sections"]

    assert sections[SECTION_REGRESSION]["state"] == SECTION_PRESENT
    assert sections[SECTION_REGRESSION]["data"] == [
        {"case_id": "TX-REGRESSION-001", "status": "FAIL"}
    ]
    assert sections[SECTION_COVERAGE]["state"] == SECTION_PRESENT
    assert sections[SECTION_COVERAGE]["data"] == ["TX-COVERAGE-001"]


async def test_review_bundle_requires_ticket_access(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """非相关人看不到别人的 PR 导领数据。"""
    owner = await _make_principal(db_connection)
    stranger = await _make_principal(db_connection)
    ticket_id = await _make_ticket(db_connection, owner=owner)
    await _make_round(db_connection, ticket_id=ticket_id, round_no=1)

    service = PrService(async_sessionmaker(bind=db_connection, expire_on_commit=False)())
    ref = await service.publish(
        git=_FakeGit(),
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        project="org/repo",
        base_commit="a" * 40,
        summary="修复",
        actions=[],
    )

    headers = {"Authorization": f"Bearer {issue_token(stranger).token}"}
    response = await client.get(f"/api/v1/prs/{ref.id}/review", headers=headers)
    assert response.status_code == 404


async def test_unknown_pr_is_404(client: httpx.AsyncClient, db_connection: AsyncConnection) -> None:
    owner = await _make_principal(db_connection)
    headers = {"Authorization": f"Bearer {issue_token(owner).token}"}
    response = await client.get(f"/api/v1/prs/{uuid.uuid4()}/review", headers=headers)
    assert response.status_code == 404


# ---------------------------------------------------------------------------
# 验收标准 7：不自建代码托管（X3）
# ---------------------------------------------------------------------------
def test_no_self_built_code_hosting() -> None:
    """X3：不得出现自建仓库 / 对象存储式的代码托管实现。

    判据：领域层不出现「把文件内容存进数据库 / 对象存储再当仓库用」的实现 ——
    即不得出现 ``git_blob`` / ``repo_content`` / ``object_store`` 这类自建表或
    自建内容存储。
    """
    forbidden = re.compile(
        r"(git_blob|repo_content|repo_files|self_hosted_git|file_blob_store)",
        re.IGNORECASE,
    )
    offenders: list[str] = []
    for path in SRC_ROOT.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if forbidden.search(text):
            offenders.append(path.relative_to(SRC_ROOT).as_posix())
    assert offenders == [], f"出现自建代码托管实现：{offenders}"
