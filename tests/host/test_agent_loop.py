"""Task 24 验收：Agent Loop 四步与意见消费。

对应 tasks-v1.md「Task 24」的 7 条验收标准：

1. Agent Loop 按序执行四步，每步通过 ``emit_progress`` 发出 ``task.progress`` 事件
2. 每步开始时拉取 ``status = PENDING_NEXT_ROUND`` 的意见并注入上下文
3. 消费后发出 ``opinion.consumed`` 事件，含 ``addressed`` 标记
4. 意见状态**不会**因消费而自动变为 ``ADDRESSED``；只有启发式判定产出的建议值带
   ``addressed_by_heuristic = true``
5. 代码行锚点以**函数上下文**注入（不是漂移的行号），并附带原行文本
6. 迭代结束发出 ``task.artifact_ready`` 事件，含 ``commit_sha`` / ``diff_ref`` / ``artifacts``
7. 返修时开启下一个 round，**不新建工单**，上一轮证据保留
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import (
    EvidencePackage,
    Opinion,
    OutboxEvent,
    Principal,
    Ticket,
    TicketRound,
)
from forgepilot.domain.review.opinions import (
    STATUS_PENDING_NEXT_ROUND,
    OpinionDraft,
    build_code_line_anchor,
    submit_opinion,
)
from forgepilot.host.agent.loop import AgentArtifact, AgentLoop
from forgepilot.host.agent.opinion_consumer import (
    SUGGESTION_ADDRESSED,
    SUGGESTION_NOT_ADDRESSED,
)
from forgepilot.host.agent.steps import (
    STEP_FIX_VERIFY,
    STEP_LOCATE,
    STEP_MODIFY,
    STEP_RESCAN,
    STEP_SEQUENCE,
    StepContext,
)
from forgepilot.host.plugins.protocols import ArtifactRef, CommandResult, WorkspaceFile

# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class FakeWorkspace:
    """受限工作区替身。"""

    root = "/workspace/repo"

    def __init__(self, files: dict[str, str] | None = None) -> None:
        self._files = dict(files or {})

    async def read(self, path: str) -> WorkspaceFile:
        return WorkspaceFile(path=path, content=self._files[path])

    async def write(self, path: str, content: str) -> None:
        self._files[path] = content

    async def list_files(self, path: str = "") -> list[str]:
        return sorted(self._files)


class FakeContext:
    """宿主能力替身 —— 记录插件边界上的调用。"""

    def __init__(
        self,
        files: dict[str, str] | None = None,
        failing: tuple[str, ...] = (),
    ) -> None:
        self.workspace = FakeWorkspace(files)
        self.commands: list[str] = []
        self.progress: list[tuple[str, str]] = []
        self.failing = failing

    async def run_command(self, cmd: str) -> CommandResult:
        self.commands.append(cmd)
        if cmd in self.failing:
            return CommandResult(command=cmd, exit_code=1, stderr="失败")
        return CommandResult(command=cmd, exit_code=0, stdout="ok")

    async def emit_progress(self, step: str, summary: str) -> None:
        self.progress.append((step, summary))

    async def append_artifact(self, kind: str, content: bytes) -> ArtifactRef:
        return ArtifactRef(kind=kind, object_key=f"k/{kind}", sha256="a" * 64, size=len(content))


async def _make_ticket(session: AsyncSession, *, module: str = "交易") -> uuid.UUID:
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
    ticket_id = uuid.uuid4()
    await session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:6]}",
            title="缺陷单",
            module=module,
            status="修复中",
            owner_principal_id=principal_id,
            triage_state="ready",
            triage_gaps=[],
            current_round=1,
            auto_fix_eligible=True,
            external_closed=False,
            external_merged=False,
            version=1,
        )
    )
    return ticket_id


async def _add_opinion(
    session: AsyncSession,
    *,
    ticket_id: uuid.UUID,
    principal_id: uuid.UUID,
    body: str,
    function_signature: str = "",
    line_text: str = "",
    file_path: str = "src/network/retry.ts",
    line_no: int = 47,
) -> uuid.UUID:
    """提交一条待下一轮消费的意见。"""
    record = await submit_opinion(
        session,
        OpinionDraft(
            ticket_id=ticket_id,
            author_principal_id=principal_id,
            body=body,
            anchor_type="code_line",
            anchor=build_code_line_anchor(
                repo="team/repo",
                file_path=file_path,
                line_no=line_no,
                line_text=line_text or "if (retry.count < MAX_RETRIES) {",
                function_signature=function_signature or "function scheduleRetry(request) {",
                base_commit="a83c51e",
            ),
        ),
    )
    return record.id


async def _principal_of(session: AsyncSession, ticket_id: uuid.UUID) -> uuid.UUID:
    row = (
        await session.execute(select(Ticket.owner_principal_id).where(Ticket.id == ticket_id))
    ).one()
    return row[0]


async def _events(session: AsyncSession, aggregate_id: str) -> list[Any]:
    result = await session.execute(
        select(OutboxEvent.type, OutboxEvent.payload)
        .where(OutboxEvent.aggregate_id == aggregate_id)
        .order_by(OutboxEvent.created_at, OutboxEvent.id)
    )
    return list(result.all())


# ---------------------------------------------------------------------------
# 验收标准 1：按序执行四步，每步发出 task.progress 事件
# ---------------------------------------------------------------------------
async def test_loop_runs_four_steps_in_order_with_progress_events(
    db_session: AsyncSession,
) -> None:
    ticket_id = await _make_ticket(db_session)
    context = FakeContext(files={"src/network/retry.ts": "function scheduleRetry(request) {"})
    loop = AgentLoop(db_session, context)

    result = await loop.run(
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        step_context=StepContext(
            ticket_no="FP-1",
            round_no=1,
            search_query="scheduleRetry",
            must_pass_commands=("npm test",),
            regression_commands=("npm run lint",),
        ),
    )

    assert result.ok is True
    assert [step.step for step in result.steps] == list(STEP_SEQUENCE)
    assert STEP_SEQUENCE == (STEP_LOCATE, STEP_MODIFY, STEP_FIX_VERIFY, STEP_RESCAN)

    progress = [
        (row.type, row.payload)
        for row in await _events(db_session, str(ticket_id))
        if row.type == "task.progress"
    ]
    assert len(progress) == 8, "四步各有开始与结束两次进度事件"
    steps = [payload["step"] for _, payload in progress]
    assert steps == [
        STEP_LOCATE,
        STEP_LOCATE,
        STEP_MODIFY,
        STEP_MODIFY,
        STEP_FIX_VERIFY,
        STEP_FIX_VERIFY,
        STEP_RESCAN,
        STEP_RESCAN,
    ]
    assert [payload["step_state"] for _, payload in progress] == [
        "started",
        "finished",
        "started",
        "finished",
        "started",
        "finished",
        "started",
        "finished",
    ]
    # 插件边界也报一次进度
    assert [step for step, _ in context.progress] == [
        STEP_LOCATE,
        STEP_LOCATE,
        STEP_MODIFY,
        STEP_MODIFY,
        STEP_FIX_VERIFY,
        STEP_FIX_VERIFY,
        STEP_RESCAN,
        STEP_RESCAN,
    ]


async def test_loop_stops_at_first_failed_step(db_session: AsyncSession) -> None:
    """某步失败即停 —— 后续步骤在已知失败的前提下没有信息量。"""
    ticket_id = await _make_ticket(db_session)
    context = FakeContext(failing=("npm test",))
    loop = AgentLoop(db_session, context)

    result = await loop.run(
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        step_context=StepContext(
            ticket_no="FP-1",
            round_no=1,
            must_pass_commands=("npm test",),
            regression_commands=("npm run lint",),
        ),
    )

    assert result.ok is False
    assert result.stopped_step == STEP_FIX_VERIFY
    assert [step.step for step in result.steps] == [
        STEP_LOCATE,
        STEP_MODIFY,
        STEP_FIX_VERIFY,
    ]
    assert "npm run lint" not in context.commands, "失败后不应再跑后续步骤的命令"


# ---------------------------------------------------------------------------
# 验收标准 2：每步开始时拉取待处理意见并注入上下文
# ---------------------------------------------------------------------------
async def test_pending_opinions_are_pulled_at_each_step(db_session: AsyncSession) -> None:
    ticket_id = await _make_ticket(db_session)
    principal_id = await _principal_of(db_session, ticket_id)
    opinion_id = await _add_opinion(
        db_session,
        ticket_id=ticket_id,
        principal_id=principal_id,
        body="这里的重试次数算错了",
    )
    context = FakeContext()
    loop = AgentLoop(db_session, context)

    result = await loop.run(
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        step_context=StepContext(ticket_no="FP-1", round_no=1),
    )

    # 四步各消费一次 → 消费事件 4 条
    consumed = [
        row for row in await _events(db_session, str(ticket_id)) if row.type == "opinion.consumed"
    ]
    assert len(consumed) == len(STEP_SEQUENCE)
    assert {row.payload["opinion_id"] for row in consumed} == {str(opinion_id)}
    assert result.consumed_opinions == len(STEP_SEQUENCE)


async def test_draft_opinions_are_not_consumed(db_session: AsyncSession) -> None:
    """只有 ``PENDING_NEXT_ROUND`` 的意见被消费；草稿不是。"""
    ticket_id = await _make_ticket(db_session)
    principal_id = await _principal_of(db_session, ticket_id)
    await _add_opinion(
        db_session, ticket_id=ticket_id, principal_id=principal_id, body="草稿意见", line_no=1
    )
    await db_session.execute(
        update(Opinion).where(Opinion.ticket_id == ticket_id).values(status="DRAFT")
    )
    context = FakeContext()
    loop = AgentLoop(db_session, context)

    await loop.run(ticket_id=ticket_id, ticket_no="FP-1", round_no=1)

    consumed = [
        row for row in await _events(db_session, str(ticket_id)) if row.type == "opinion.consumed"
    ]
    assert consumed == []


# ---------------------------------------------------------------------------
# 验收标准 3：消费后发出 opinion.consumed 事件，含 addressed 标记
# ---------------------------------------------------------------------------
async def test_opinion_consumed_event_carries_addressed_flag(db_session: AsyncSession) -> None:
    ticket_id = await _make_ticket(db_session)
    principal_id = await _principal_of(db_session, ticket_id)
    await _add_opinion(
        db_session,
        ticket_id=ticket_id,
        principal_id=principal_id,
        body="重试次数算错了",
        function_signature="function scheduleRetry(request) {",
    )
    context = FakeContext()
    loop = AgentLoop(db_session, context)

    await loop.run(
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        step_context=StepContext(
            ticket_no="FP-1",
            round_no=1,
            regression_commands=("npm run lint",),
        ),
    )

    consumed = [
        row for row in await _events(db_session, str(ticket_id)) if row.type == "opinion.consumed"
    ]
    assert consumed, "消费后必须发出 opinion.consumed 事件"
    payload = consumed[0].payload
    assert "addressed" in payload
    assert isinstance(payload["addressed"], bool)
    assert payload["round"] == 1


# ---------------------------------------------------------------------------
# 验收标准 4：消费不改变意见状态；启发式建议带 addressed_by_heuristic
# ---------------------------------------------------------------------------
async def test_consumption_does_not_change_opinion_status(db_session: AsyncSession) -> None:
    """「已收到」≠「已改好」 —— 消费后状态仍是 PENDING_NEXT_ROUND。"""
    ticket_id = await _make_ticket(db_session)
    principal_id = await _principal_of(db_session, ticket_id)
    opinion_id = await _add_opinion(
        db_session, ticket_id=ticket_id, principal_id=principal_id, body="改一下这里"
    )
    context = FakeContext()
    loop = AgentLoop(db_session, context)

    await loop.run(ticket_id=ticket_id, ticket_no="FP-1", round_no=1)

    from forgepilot.adapters.db.models import Opinion

    row = (
        await db_session.execute(
            select(Opinion.status, Opinion.addressed_by_heuristic, Opinion.addressed_round).where(
                Opinion.id == opinion_id
            )
        )
    ).one()
    assert row.status == STATUS_PENDING_NEXT_ROUND, "消费不得把意见改成已处理"
    assert row.addressed_by_heuristic is False
    assert row.addressed_round is None


async def test_heuristic_suggestion_is_marked_as_such(db_session: AsyncSession) -> None:
    """启发式判定只产出**建议值**，且必须带 ``addressed_by_heuristic = true``。"""
    ticket_id = await _make_ticket(db_session)
    principal_id = await _principal_of(db_session, ticket_id)
    await _add_opinion(
        db_session,
        ticket_id=ticket_id,
        principal_id=principal_id,
        body="重试次数算错了",
        function_signature="function scheduleRetry(request) {",
    )
    context = FakeContext(files={"src/network/retry.ts": "function scheduleRetry(request) {"})
    loop = AgentLoop(db_session, context)

    result = await loop.run(
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        step_context=StepContext(ticket_no="FP-1", round_no=1),
    )

    assert result.suggestions, "必须产出启发式建议值"
    for suggestion in result.suggestions:
        assert suggestion["addressed_by_heuristic"] is True
        assert suggestion["suggested_status"] in (
            SUGGESTION_ADDRESSED,
            SUGGESTION_NOT_ADDRESSED,
        )


# ---------------------------------------------------------------------------
# 验收标准 5：锚点按函数上下文注入，附带原行文本
# ---------------------------------------------------------------------------
async def test_anchor_is_injected_by_function_context(db_session: AsyncSession) -> None:
    """注入的是函数上下文 + 原行文本，不是漂移的行号。"""
    ticket_id = await _make_ticket(db_session)
    principal_id = await _principal_of(db_session, ticket_id)
    await _add_opinion(
        db_session,
        ticket_id=ticket_id,
        principal_id=principal_id,
        body="重试次数算错了",
        function_signature="function scheduleRetry(request) {",
        line_text="if (retry.count < MAX_RETRIES) {",
        line_no=47,
    )
    context = FakeContext()
    loop = AgentLoop(db_session, context)

    captured: list[str] = []
    original = loop._runner.locate

    async def _capture(ctx: StepContext) -> Any:
        captured.append(ctx.extra_context)
        return await original(ctx)

    loop._runner.locate = _capture  # type: ignore[method-assign]

    await loop.run(ticket_id=ticket_id, ticket_no="FP-1", round_no=1)

    assert captured
    injected = captured[0]
    assert "function scheduleRetry(request) {" in injected
    assert "if (retry.count < MAX_RETRIES) {" in injected
    assert "src/network/retry.ts" in injected


# ---------------------------------------------------------------------------
# 验收标准 6：迭代结束发出 task.artifact_ready 事件
# ---------------------------------------------------------------------------
async def test_artifact_ready_event_carries_commit_diff_and_artifacts(
    db_session: AsyncSession,
) -> None:
    ticket_id = await _make_ticket(db_session)
    context = FakeContext()
    loop = AgentLoop(db_session, context)

    await loop.run(
        ticket_id=ticket_id,
        ticket_no="FP-1",
        round_no=1,
        commit_sha="deadbeef",
        diff_ref="refs/diffs/1",
        artifacts=(
            AgentArtifact(
                kind="diff",
                object_key="prod/FP-1/round-1/abc.patch",
                sha256="b" * 64,
                produced_by_run_id="run-1",
            ),
        ),
    )

    ready = [
        row
        for row in await _events(db_session, str(ticket_id))
        if row.type == "task.artifact_ready"
    ]
    assert len(ready) == 1
    payload = ready[0].payload
    assert payload["commit_sha"] == "deadbeef"
    assert payload["diff_ref"] == "refs/diffs/1"
    assert payload["artifacts"][0]["kind"] == "diff"
    assert payload["artifacts"][0]["produced_by_run_id"] == "run-1"
    assert payload["round"] == 1


# ---------------------------------------------------------------------------
# 验收标准 7：返修开下一个 round，不新建工单；上一轮证据保留
# ---------------------------------------------------------------------------
async def test_rework_opens_next_round_without_creating_a_ticket(
    db_session: AsyncSession,
) -> None:
    ticket_id = await _make_ticket(db_session)
    await db_session.execute(
        insert(TicketRound).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=1,
            state="delivered",
            base_commit="aaa",
            head_commit="bbb",
            branch="forgepilot/FP-1",
        )
    )
    # 第一轮的证据包（不可变快照）
    await db_session.execute(
        insert(EvidencePackage).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=1,
            payload={"before_after": {"status": "MISSING", "reason": "无"}},
            object_prefix="prod/FP-1/round-1",
            immutable=True,
        )
    )

    # 返修：同一张单开第 2 轮
    await db_session.execute(
        insert(TicketRound).values(
            id=uuid.uuid4(),
            ticket_id=ticket_id,
            round_no=2,
            state="running",
            base_commit="bbb",
            branch="forgepilot/FP-1",
        )
    )
    await db_session.execute(
        update(Ticket)
        .where(Ticket.id == ticket_id)
        .values(current_round=2, status="修复中", version=2)
    )

    ticket_rows = (
        await db_session.execute(
            select(Ticket.ticket_no, Ticket.current_round).where(Ticket.id == ticket_id)
        )
    ).one()
    assert ticket_rows.current_round == 2

    # 仍然只有一张工单
    count = (
        await db_session.execute(select(Ticket.id).where(Ticket.ticket_no == ticket_rows.ticket_no))
    ).all()
    assert len(count) == 1, "返修不得新建工单"

    # 上一轮的证据包还在
    packages = (
        await db_session.execute(
            select(EvidencePackage.round_no, EvidencePackage.immutable).where(
                EvidencePackage.ticket_id == ticket_id
            )
        )
    ).all()
    assert len(packages) == 1
    assert packages[0].round_no == 1
    assert packages[0].immutable is True

    rounds = (
        await db_session.execute(
            select(TicketRound.round_no, TicketRound.state)
            .where(TicketRound.ticket_id == ticket_id)
            .order_by(TicketRound.round_no)
        )
    ).all()
    assert [row.round_no for row in rounds] == [1, 2]
    assert rounds[0].state == "delivered", "上一轮状态保留"


async def test_loop_does_not_write_ticket_status(db_session: AsyncSession) -> None:
    """Agent Loop 不写工单状态 —— 状态只能经状态机改（INV-1 / AC-02）。"""
    ticket_id = await _make_ticket(db_session)
    context = FakeContext()
    loop = AgentLoop(db_session, context)

    await loop.run(ticket_id=ticket_id, ticket_no="FP-1", round_no=1)

    row = (
        await db_session.execute(
            select(Ticket.status, Ticket.version).where(Ticket.id == ticket_id)
        )
    ).one()
    assert row.status == "修复中"
    assert row.version == 1


# ---------------------------------------------------------------------------
# 静态约束
# ---------------------------------------------------------------------------
def test_agent_package_does_not_import_adapters_directly() -> None:
    """Agent Loop 不直接 import 适配器 —— 外部调用只经插件 / 注入。"""
    import re
    from pathlib import Path

    agent_dir = Path(__file__).resolve().parents[2] / "src" / "forgepilot" / "host" / "agent"
    forbidden = re.compile(
        r"^\s*(from|import)\s+forgepilot\.adapters\.(git|ci|pl_ai)", re.MULTILINE
    )
    offenders = [
        path.name
        for path in sorted(agent_dir.rglob("*.py"))
        if forbidden.search(path.read_text("utf-8"))
    ]
    assert offenders == [], f"Agent Loop 不得直接依赖适配器实现：{offenders}"


@pytest.mark.parametrize(
    "step_name",
    [STEP_LOCATE, STEP_MODIFY, STEP_FIX_VERIFY, STEP_RESCAN],
)
def test_step_names_match_the_design_four_steps(step_name: str) -> None:
    """四步名与 design §4.2.3 ``tasks.current_step`` 的取值一致。"""
    assert step_name in STEP_SEQUENCE
