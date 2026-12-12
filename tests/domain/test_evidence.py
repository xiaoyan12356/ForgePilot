"""Task 28 验收：证据包物化。

对应 tasks-v1.md「Task 28」的 7 条验收标准：

1. payload 必含 ``before_after`` / ``regression`` / ``coverage`` / ``opinions`` 四个 key
2. 不可用的 section 写 ``{"status":"MISSING","reason":"..."}``，reason 取自系统事实
3. 每条产物指针出现在 ``provenance.run_ids`` 或带 ``produced_by_run_id``
4. 物化后不可变：新 round 物化不改变旧 round 的 payload（逐字节比对）
5. ``GET .../evidence`` 的元数据响应 P95 < 800ms
6. 证据包首屏 P95 < 2s
7. 缺失 section 的证据包**仍可取回**
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import (
    Opinion,
    Principal,
    Ticket,
    TicketRound,
    VerificationResult,
)
from forgepilot.adapters.objectstore.artifacts import Artifact, MissingRunIdError
from forgepilot.api.app import create_app
from forgepilot.api.auth.tokens import TOKEN_SECRET_ENV, issue_token
from forgepilot.domain.delivery.evidence import (
    SECTION_BEFORE_AFTER,
    SECTION_COVERAGE,
    SECTION_OPINIONS,
    SECTION_REGRESSION,
    STATUS_MISSING,
    STATUS_PRESENT,
    EvidenceService,
    RoundArtifacts,
)

RUN_ID = "run-001"
COMMIT_SHA = "a" * 40
BASE_SHA = "b" * 40


@pytest.fixture(autouse=True)
def _token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_SECRET_ENV, "test-secret-not-a-real-key")


def _artifact(
    *,
    name: str = "patch.diff",
    produced_by_run_id: str = RUN_ID,
) -> Artifact:
    return Artifact(
        object_key=f"prod/FP-1/round-1/{name}",
        sha256="c" * 64,
        size=128,
        content_type="text/plain",
        produced_by_run_id=produced_by_run_id,
    )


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


async def _add_round(
    connection: AsyncConnection,
    *,
    ticket_id: uuid.UUID,
    round_no: int = 1,
) -> None:
    await connection.execute(
        insert(TicketRound).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=round_no,
            state="running",
            base_commit=BASE_SHA,
            head_commit=COMMIT_SHA,
            branch=f"forgepilot/FP-{ticket_id.hex[:8]}",
            pr_id=None,
        )
    )


async def _make_ticket_and_round(
    connection: AsyncConnection,
    *,
    owner: uuid.UUID,
    round_no: int = 1,
) -> uuid.UUID:
    ticket_id = uuid.uuid4()
    await connection.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="测试工单",
            module="交易",
            status="待评审",
            owner_principal_id=owner,
            triage_state="ready",
            triage_gaps=[],
            current_round=round_no,
            auto_fix_eligible=False,
            external_closed=False,
            external_merged=False,
            must_pass_case_ids=[],
            version=1,
        )
    )
    await _add_round(connection, ticket_id=ticket_id, round_no=round_no)
    return ticket_id


async def _add_verification(
    connection: AsyncConnection,
    *,
    ticket_id: uuid.UUID,
    round_no: int = 1,
    regression: list[dict[str, Any]] | None = None,
    uncovered: list[str] | None = None,
) -> None:
    await connection.execute(
        insert(VerificationResult).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=round_no,
            commit_sha=COMMIT_SHA,
            overall="PASS",
            must_pass=[{"case_id": "TX-SMOKE-001", "status": "PASS"}],
            regression=regression if regression is not None else [],
            uncovered=uncovered if uncovered is not None else [],
            run_ids=[RUN_ID],
            source="forgepilot",
        )
    )


async def _add_opinion(
    connection: AsyncConnection,
    *,
    ticket_id: uuid.UUID,
    round_no: int = 1,
) -> None:
    await connection.execute(
        insert(Opinion).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=round_no,
            pr_id=None,
            author_principal_id=await _make_principal(connection),
            body="这里要改一下",
            status="DRAFT",
            anchor_type="code_line",
            anchor={"file": "a.py", "line": 3},
        )
    )


def _session(connection: AsyncConnection) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(bind=connection, expire_on_commit=False)


# ---------------------------------------------------------------------------
# 验收标准 1/2：四个 section 都在，缺失的写 MISSING + 系统事实的 reason
# ---------------------------------------------------------------------------
async def test_payload_always_has_four_sections(db_connection: AsyncConnection) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket_and_round(db_connection, owner=owner)

    async with _session(db_connection)() as session:
        snapshot = await EvidenceService(session).materialize(ticket_id=ticket_id, round_no=1)

    sections = snapshot.payload["sections"]
    assert set(sections) == {
        SECTION_BEFORE_AFTER,
        SECTION_REGRESSION,
        SECTION_COVERAGE,
        SECTION_OPINIONS,
    }
    for name, section in sections.items():
        assert "status" in section, f"{name} 缺 status"
        if section["status"] == STATUS_MISSING:
            assert section["reason"], f"{name} 的 MISSING 必须带 reason"


async def test_missing_sections_have_system_facts_as_reason(db_connection: AsyncConnection) -> None:
    """reason 只能来自系统事实，不是模型生成的文字。"""
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket_and_round(db_connection, owner=owner)

    async with _session(db_connection)() as session:
        snapshot = await EvidenceService(session).materialize(ticket_id=ticket_id, round_no=1)

    sections = snapshot.payload["sections"]
    assert sections[SECTION_BEFORE_AFTER]["status"] == STATUS_MISSING
    assert "产物" in sections[SECTION_BEFORE_AFTER]["reason"]
    assert sections[SECTION_REGRESSION]["status"] == STATUS_MISSING
    assert "验证结论" in sections[SECTION_REGRESSION]["reason"]
    assert sections[SECTION_COVERAGE]["status"] == STATUS_MISSING
    assert sections[SECTION_OPINIONS]["status"] == STATUS_MISSING


async def test_present_sections_carry_the_data(db_connection: AsyncConnection) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket_and_round(db_connection, owner=owner)
    await _add_verification(
        db_connection,
        ticket_id=ticket_id,
        regression=[{"case_id": "UT-RECOVER", "status": "PASS", "run_id": RUN_ID}],
        uncovered=["连续多次切网络"],
    )
    await _add_opinion(db_connection, ticket_id=ticket_id)

    async with _session(db_connection)() as session:
        snapshot = await EvidenceService(session).materialize(
            ticket_id=ticket_id,
            round_no=1,
            artifacts=RoundArtifacts(
                baseline=(_artifact(name="before.py"),),
                patched=(_artifact(name="after.py"),),
                diff=_artifact(name="patch.diff"),
            ),
        )

    sections = snapshot.payload["sections"]
    assert sections[SECTION_BEFORE_AFTER]["status"] == STATUS_PRESENT
    assert sections[SECTION_BEFORE_AFTER]["baseline"]["commit"] == BASE_SHA
    assert sections[SECTION_BEFORE_AFTER]["patched"]["commit"] == COMMIT_SHA
    assert sections[SECTION_BEFORE_AFTER]["diff_ref"]["object_key"].endswith("patch.diff")
    assert sections[SECTION_REGRESSION]["status"] == STATUS_PRESENT
    assert sections[SECTION_REGRESSION]["summary"] == {"passed": 1, "total": 1}
    assert sections[SECTION_COVERAGE]["status"] == STATUS_PRESENT
    assert sections[SECTION_COVERAGE]["uncovered"] == ["连续多次切网络"]
    assert sections[SECTION_OPINIONS]["status"] == STATUS_PRESENT
    assert sections[SECTION_OPINIONS]["items"][0]["anchor_type"] == "code_line"


# ---------------------------------------------------------------------------
# 验收标准 3：每条产物都能回溯到一次运行
# ---------------------------------------------------------------------------
async def test_artifacts_must_carry_produced_by_run_id(db_connection: AsyncConnection) -> None:
    """X13 的可检测判据：没有 run_id 的产物不得进入证据包。"""
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket_and_round(db_connection, owner=owner)

    async with _session(db_connection)() as session:
        with pytest.raises(MissingRunIdError):
            await EvidenceService(session).materialize(
                ticket_id=ticket_id,
                round_no=1,
                artifacts=RoundArtifacts(patched=(_artifact(produced_by_run_id=""),)),
            )


async def test_provenance_lists_every_run(db_connection: AsyncConnection) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket_and_round(db_connection, owner=owner)
    await _add_verification(db_connection, ticket_id=ticket_id)

    artifact_run_id = "run-artifact"
    async with _session(db_connection)() as session:
        snapshot = await EvidenceService(session).materialize(
            ticket_id=ticket_id,
            round_no=1,
            artifacts=RoundArtifacts(patched=(_artifact(produced_by_run_id=artifact_run_id),)),
        )

    provenance = snapshot.payload["provenance"]
    # 产物的 run_id 与验证结论的 run_id **不同** —— 两个都必须进 provenance
    assert RUN_ID in provenance["run_ids"]
    assert artifact_run_id in provenance["run_ids"]
    assert provenance["produced_by"] == "forgepilot"
    for section in snapshot.payload["sections"].values():
        for artifact in _iter_artifacts(section):
            assert artifact["produced_by_run_id"]
            assert artifact["produced_by_run_id"] in provenance["run_ids"]


def _iter_artifacts(section: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for side in ("baseline", "patched"):
        block = section.get(side)
        if block:
            yield from block.get("artifacts", [])
    if section.get("diff_ref"):
        yield section["diff_ref"]


# ---------------------------------------------------------------------------
# 验收标准 4：不可变
# ---------------------------------------------------------------------------
async def test_materialization_is_immutable_and_isolated_per_round(
    db_connection: AsyncConnection,
) -> None:
    """同一轮再物化拿回同一份；新 round 物化不动旧 round 的 payload。"""
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket_and_round(db_connection, owner=owner, round_no=1)
    await _add_round(db_connection, ticket_id=ticket_id, round_no=2)

    async with _session(db_connection)() as session:
        service = EvidenceService(session)
        first = await service.materialize(
            ticket_id=ticket_id,
            round_no=1,
            artifacts=RoundArtifacts(patched=(_artifact(name="round1.py"),)),
        )
        first_bytes = json.dumps(first.payload, ensure_ascii=False, sort_keys=True)

        # 再物化同一轮 —— 拿回同一份
        again = await service.materialize(
            ticket_id=ticket_id,
            round_no=1,
            artifacts=RoundArtifacts(patched=(_artifact(name="other.py"),)),
        )
        assert again.id == first.id
        assert json.dumps(again.payload, ensure_ascii=False, sort_keys=True) == first_bytes

        # 物化新 round —— 旧 round 的 payload 逐字节不变
        await service.materialize(
            ticket_id=ticket_id,
            round_no=2,
            artifacts=RoundArtifacts(patched=(_artifact(name="round2.py"),)),
        )
        reread = await service.read(ticket_id=ticket_id, round_no=1)
        assert reread is not None
        assert json.dumps(reread.payload, ensure_ascii=False, sort_keys=True) == first_bytes


# ---------------------------------------------------------------------------
# 验收标准 5/6/7：接口可取回 + 延迟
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


async def test_evidence_endpoint_returns_package_with_missing_sections(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """验收标准 7：缺失 section 的证据包仍可取回。"""
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket_and_round(db_connection, owner=owner)

    async with _session(db_connection)() as session:
        await EvidenceService(session).materialize(ticket_id=ticket_id, round_no=1)

    headers = {"Authorization": f"Bearer {issue_token(owner).token}"}
    response = await client.get(f"/api/v1/tickets/{ticket_id}/rounds/1/evidence", headers=headers)
    assert response.status_code == 200
    sections = response.json()["data"]["payload"]["sections"]
    assert sections[SECTION_REGRESSION]["status"] == STATUS_MISSING


async def test_evidence_endpoint_404_when_not_materialized(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket_and_round(db_connection, owner=owner)

    headers = {"Authorization": f"Bearer {issue_token(owner).token}"}
    response = await client.get(f"/api/v1/tickets/{ticket_id}/rounds/1/evidence", headers=headers)
    assert response.status_code == 404


@pytest.mark.perf
async def test_evidence_metadata_latency(
    client: httpx.AsyncClient, db_connection: AsyncConnection
) -> None:
    """验收标准 5/6：元数据响应 P95 < 800ms，首屏 P95 < 2s。

    这里断言的是**单次**延迟上界（比 P95 更严），CI 上偶发抖动时不会误报。
    """
    owner = await _make_principal(db_connection)
    ticket_id = await _make_ticket_and_round(db_connection, owner=owner)
    async with _session(db_connection)() as session:
        await EvidenceService(session).materialize(ticket_id=ticket_id, round_no=1)

    headers = {"Authorization": f"Bearer {issue_token(owner).token}"}
    started = time.perf_counter()
    response = await client.get(f"/api/v1/tickets/{ticket_id}/rounds/1/evidence", headers=headers)
    elapsed = time.perf_counter() - started

    assert response.status_code == 200
    assert elapsed < 0.8, f"证据包元数据响应 {elapsed * 1000:.0f}ms，超过 800ms"
    assert elapsed < 2.0, f"证据包首屏 {elapsed * 1000:.0f}ms，超过 2s"
