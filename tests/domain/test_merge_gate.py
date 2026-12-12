"""Task 14 验收：合入闸门的 5 条拒绝校验（design §3.2.3 / AC-11 / X4）。

闸门校验顺序固定，任一不通过即拒绝：

1. 发起人是该单所属模块 owner（或代理 owner）？ 否 → 403 ``FORBIDDEN_NOT_OWNER``
2. 存在暂存意见（``DRAFT`` / ``PENDING_NEXT_ROUND``）？ 是 → 422 ``PENDING_REVIEW_OPINIONS``
3. ``verification_result.overall == PASS``？ 否 → 422 ``VERIFICATION_NOT_PASSED``
4. PR 状态是 open 且未外部合入？ 否 → 409 ``PR_NOT_MERGEABLE``
5. 合入子状态机允许进入「合并中」？ 否 → 409 ``PR_NOT_MERGEABLE``

顺序**不能改**：owner 校验排在意见与验证结论之前 —— 否则非 owner 能通过
「你的意见还没处理」这种信息探测这张单的评审状态。

本文件走 ``CommandService.submit``（领域层唯一写入口），因为**顺序**只有在
命令服务里才成立：闸门本身只管第 2~5 条，第 1 条由能力判定负责。
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Opinion, Pr, Principal, Ticket, VerificationResult
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.errors import DomainError
from forgepilot.domain.review.opinions import (
    STATUS_ADDRESSED,
    STATUS_DRAFT,
    STATUS_NOT_ADDRESSED,
    STATUS_PENDING_NEXT_ROUND,
)
from forgepilot.domain.tickets.commands import CommandAccepted, CommandRequest, CommandService
from forgepilot.domain.tickets.transitions import MERGE

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "forgepilot"

#: 闸门允许的 PR 状态（design §3.2.3 第 4 条）
OPEN_PR_STATE = "open"
#: 合入子状态机允许进入「合并中」的起始状态（design §3.2.3 第 5 条）
MERGEABLE_MERGE_STATE = "NOT_STARTED"
#: 验证通过是合入的唯一依据（design §3.2.3 第 3 条）
PASS = "PASS"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------
async def _make_principal(
    session: AsyncSession,
    *,
    groups: list[str] | None = None,
    active: bool = True,
) -> PrincipalContext:
    principal_id = uuid.uuid4()
    await session.execute(
        insert(Principal).values(
            id=principal_id,
            external_id=f"ext-{principal_id}",
            name="测试用户",
            groups=groups or [],
            active=active,
        )
    )
    return PrincipalContext(id=principal_id, groups=tuple(groups or []), active=active)


async def _make_ticket(
    session: AsyncSession,
    *,
    owner: uuid.UUID,
    module_owner: uuid.UUID | None = None,
    status: str = "待评审",
) -> uuid.UUID:
    ticket_id = uuid.uuid4()
    await session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="测试工单",
            module="模块",
            status=status,
            owner_principal_id=owner,
            deputy_principal_id=None,
            module_owner_principal_id=module_owner,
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


async def _make_opinion(
    session: AsyncSession,
    *,
    ticket_id: uuid.UUID,
    author: uuid.UUID,
    status: str,
) -> uuid.UUID:
    opinion_id = uuid.uuid4()
    await session.execute(
        insert(Opinion).values(
            id=opinion_id,
            ticket_id=ticket_id,
            round_no=1,
            pr_id=None,
            author_principal_id=author,
            body="评审意见",
            status=status,
            anchor_type="code_line",
            anchor={"file": "a.py", "line": 1},
            addressed_round=None,
            addressed_by_heuristic=False,
        )
    )
    return opinion_id


async def _make_verification(
    session: AsyncSession,
    *,
    ticket_id: uuid.UUID,
    overall: str,
    round_no: int = 1,
) -> uuid.UUID:
    result_id = uuid.uuid4()
    await session.execute(
        insert(VerificationResult).values(
            id=result_id,
            ticket_id=ticket_id,
            round_no=round_no,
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
    session: AsyncSession,
    *,
    ticket_id: uuid.UUID,
    state: str = OPEN_PR_STATE,
    merge_state: str = MERGEABLE_MERGE_STATE,
    external_merge: bool = False,
    round_no: int | None = 1,
) -> uuid.UUID:
    pr_id = uuid.uuid4()
    await session.execute(
        insert(Pr).values(
            id=pr_id,
            ticket_id=ticket_id,
            round_no=round_no,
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


async def _submit_merge(
    session: AsyncSession, ticket_id: uuid.UUID, principal: PrincipalContext
) -> CommandAccepted:
    service = CommandService(session)
    return await service.submit(
        CommandRequest(ticket_id=ticket_id, command=MERGE),
        principal,
    )


async def _ticket_status(session: AsyncSession, ticket_id: uuid.UUID) -> str:
    row = (await session.execute(select(Ticket.status).where(Ticket.id == ticket_id))).one()
    return row[0]


# ---------------------------------------------------------------------------
# 验收标准 1：5 条拒绝各有 1 条用例，错误码依次为
# 403 FORBIDDEN_NOT_OWNER / 422 PENDING_REVIEW_OPINIONS / 422 VERIFICATION_NOT_PASSED
# / 409 PR_NOT_MERGEABLE / 409 PR_NOT_MERGEABLE
# ---------------------------------------------------------------------------
async def test_reject_1_non_owner_is_forbidden(db_session: AsyncSession) -> None:
    """第 1 条：不是模块 owner 也不能是代理人 → 403 FORBIDDEN_NOT_OWNER。"""
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    stranger = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)

    with pytest.raises(DomainError) as exc_info:
        await _submit_merge(db_session, ticket_id, stranger)

    assert exc_info.value.error_code == "FORBIDDEN_NOT_OWNER"
    assert exc_info.value.http_status == 403


async def test_reject_2_held_opinion_is_pending_review_opinions(db_session: AsyncSession) -> None:
    """第 2 条：存在暂存意见 → 422 PENDING_REVIEW_OPINIONS。"""
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_opinion(db_session, ticket_id=ticket_id, author=owner.id, status=STATUS_DRAFT)

    with pytest.raises(DomainError) as exc_info:
        await _submit_merge(db_session, ticket_id, module_owner)

    assert exc_info.value.error_code == "PENDING_REVIEW_OPINIONS"
    assert exc_info.value.http_status == 422


async def test_reject_3_verification_not_passed(db_session: AsyncSession) -> None:
    """第 3 条：验证结论不是 PASS → 422 VERIFICATION_NOT_PASSED。"""
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_verification(db_session, ticket_id=ticket_id, overall="FAIL")

    with pytest.raises(DomainError) as exc_info:
        await _submit_merge(db_session, ticket_id, module_owner)

    assert exc_info.value.error_code == "VERIFICATION_NOT_PASSED"
    assert exc_info.value.http_status == 422


async def test_reject_4_pr_state_or_external_merge_blocks(db_session: AsyncSession) -> None:
    """第 4 条：PR 不是 open 或已在外部合入 → 409 PR_NOT_MERGEABLE。"""
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)

    for state, external_merge in (("closed", False), ("merged", False), (OPEN_PR_STATE, True)):
        ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
        await _make_verification(db_session, ticket_id=ticket_id, overall=PASS)
        await _make_pr(
            db_session,
            ticket_id=ticket_id,
            state=state,
            external_merge=external_merge,
        )

        with pytest.raises(DomainError) as exc_info:
            await _submit_merge(db_session, ticket_id, module_owner)

        assert exc_info.value.error_code == "PR_NOT_MERGEABLE", f"state={state}"
        assert exc_info.value.http_status == 409, f"state={state}"


async def test_reject_5_merge_state_machine_blocks(db_session: AsyncSession) -> None:
    """第 5 条：合入子状态机不在「合并中」的起始态 → 409 PR_NOT_MERGEABLE。"""
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_verification(db_session, ticket_id=ticket_id, overall=PASS)
    await _make_pr(db_session, ticket_id=ticket_id, merge_state="MERGED")

    with pytest.raises(DomainError) as exc_info:
        await _submit_merge(db_session, ticket_id, module_owner)

    assert exc_info.value.error_code == "PR_NOT_MERGEABLE"
    assert exc_info.value.http_status == 409


# ---------------------------------------------------------------------------
# 验收标准 2：UNVERIFIABLE 与 FAIL 均被拒绝（不只拒绝 FAIL）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("overall", ["FAIL", "UNVERIFIABLE"])
async def test_non_pass_verification_is_always_rejected(
    db_session: AsyncSession, overall: str
) -> None:
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_verification(db_session, ticket_id=ticket_id, overall=overall)
    await _make_pr(db_session, ticket_id=ticket_id)

    with pytest.raises(DomainError) as exc_info:
        await _submit_merge(db_session, ticket_id, module_owner)

    assert exc_info.value.error_code == "VERIFICATION_NOT_PASSED"
    assert exc_info.value.http_status == 422


async def test_missing_verification_is_rejected(db_session: AsyncSession) -> None:
    """没有验证结论同样不能合入 —— 不是「没结论就放行」。"""
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_pr(db_session, ticket_id=ticket_id)

    with pytest.raises(DomainError) as exc_info:
        await _submit_merge(db_session, ticket_id, module_owner)

    assert exc_info.value.error_code == "VERIFICATION_NOT_PASSED"
    assert exc_info.value.http_status == 422


# ---------------------------------------------------------------------------
# 验收标准 3：校验顺序 —— owner 排在意见与验证结论之前
# ---------------------------------------------------------------------------
async def test_owner_check_precedes_opinion_and_verification(db_session: AsyncSession) -> None:
    """非 owner 同时踩中意见与验证两条时，报的必须是 owner 错。

    顺序反了会让无权的人通过错误信息探测这张单的评审状态。
    """
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    stranger = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_opinion(db_session, ticket_id=ticket_id, author=owner.id, status=STATUS_DRAFT)
    await _make_verification(db_session, ticket_id=ticket_id, overall="FAIL")

    with pytest.raises(DomainError) as exc_info:
        await _submit_merge(db_session, ticket_id, stranger)

    assert exc_info.value.error_code == "FORBIDDEN_NOT_OWNER"
    assert exc_info.value.http_status == 403


async def test_opinion_check_precedes_verification_check(db_session: AsyncSession) -> None:
    """owner 合法时，意见错优先于验证结论错 —— 同样是固定顺序的一部分。"""
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_opinion(db_session, ticket_id=ticket_id, author=owner.id, status=STATUS_DRAFT)
    await _make_verification(db_session, ticket_id=ticket_id, overall="FAIL")

    with pytest.raises(DomainError) as exc_info:
        await _submit_merge(db_session, ticket_id, module_owner)

    assert exc_info.value.error_code == "PENDING_REVIEW_OPINIONS"


# ---------------------------------------------------------------------------
# 验收标准 4：PR 已合入后再次请求 merge 返回 409，且工单状态不发生变更
# ---------------------------------------------------------------------------
async def test_merge_after_pr_merged_returns_409_and_leaves_ticket_unchanged(
    db_session: AsyncSession,
) -> None:
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_verification(db_session, ticket_id=ticket_id, overall=PASS)
    await _make_pr(db_session, ticket_id=ticket_id, state="merged", merge_state="MERGED")

    before_status = await _ticket_status(db_session, ticket_id)
    before_version = (
        await db_session.execute(select(Ticket.version).where(Ticket.id == ticket_id))
    ).one()[0]

    with pytest.raises(DomainError) as exc_info:
        await _submit_merge(db_session, ticket_id, module_owner)

    assert exc_info.value.error_code == "PR_NOT_MERGEABLE"
    assert exc_info.value.http_status == 409
    assert await _ticket_status(db_session, ticket_id) == before_status
    after_version = (
        await db_session.execute(select(Ticket.version).where(Ticket.id == ticket_id))
    ).one()[0]
    assert after_version == before_version, "被拒绝的合入不得改动工单"


# ---------------------------------------------------------------------------
# 验收标准 5：暂存意见的判定口径为 status ∈ {DRAFT, PENDING_NEXT_ROUND}
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "opinion_status",
    [STATUS_DRAFT, STATUS_PENDING_NEXT_ROUND],
)
async def test_held_opinion_statuses_block_merge(
    db_session: AsyncSession, opinion_status: str
) -> None:
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_opinion(db_session, ticket_id=ticket_id, author=owner.id, status=opinion_status)

    with pytest.raises(DomainError) as exc_info:
        await _submit_merge(db_session, ticket_id, module_owner)

    assert exc_info.value.error_code == "PENDING_REVIEW_OPINIONS"


@pytest.mark.parametrize("opinion_status", [STATUS_ADDRESSED, STATUS_NOT_ADDRESSED])
async def test_resolved_opinion_statuses_do_not_block_merge(
    db_session: AsyncSession, opinion_status: str
) -> None:
    """已处理 / 未采纳的意见不算「暂存」—— 不阻塞合入。"""
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_opinion(db_session, ticket_id=ticket_id, author=owner.id, status=opinion_status)
    await _make_verification(db_session, ticket_id=ticket_id, overall=PASS)
    await _make_pr(db_session, ticket_id=ticket_id)

    accepted = await _submit_merge(db_session, ticket_id, module_owner)
    assert accepted.resulting_status == "已完成"


# ---------------------------------------------------------------------------
# 验收标准 6：代码中不存在任何无用户请求上下文的 merge 调用路径（grep 判定）
# ---------------------------------------------------------------------------
def _python_sources() -> list[Path]:
    return sorted(SRC_ROOT.rglob("*.py"))


def test_no_merge_call_path_without_user_request_context() -> None:
    """X4 红线：合入只能由人发起。

    判定方式（grep）：闸门的两个入口只允许被命令服务调用，而命令服务一定带
    principal；Git 适配器的 ``merge_pull_request`` 只允许被**合入执行器**调用
    （它只执行已被人受理的合入请求），后台模块一律不允许。
    """
    gate_callers: set[str] = set()
    git_merge_callers: set[str] = set()

    for path in _python_sources():
        text = path.read_text(encoding="utf-8")
        relative = path.relative_to(SRC_ROOT).as_posix()
        if re.search(r"\bevaluate_merge_gate\s*\(", text) and relative != (
            "domain/delivery/merge_gate.py"
        ):
            gate_callers.add(relative)
        if re.search(r"\braise_for_decision\s*\(", text) and relative != (
            "domain/delivery/merge_gate.py"
        ):
            gate_callers.add(relative)
        if re.search(r"\bmerge_pull_request\s*\(", text) and relative != "adapters/git.py":
            git_merge_callers.add(relative)

    # 闸门的调用方只能是**人发起的**两条路径：命令服务（command=merge）与
    # PR 级合入接口（POST /prs/{id}/merge）。两者都带 principal。
    assert gate_callers == {"domain/tickets/commands.py", "domain/delivery/merge.py"}, (
        f"闸门出现了预期外的调用方：{sorted(gate_callers)}"
    )
    assert git_merge_callers <= {"domain/delivery/merge.py"}, (
        f"合入动作出现了无用户请求上下文的调用方：{sorted(git_merge_callers)}"
    )
    assert not any(
        relative.startswith(("workers/", "host/", "orchestration/"))
        for relative in git_merge_callers
    ), f"后台模块发起了合入：{sorted(git_merge_callers)}"


def test_command_service_requires_a_principal_for_merge() -> None:
    """命令服务的 merge 分支必须走能力判定，签名里不能没有 principal。"""
    source = (SRC_ROOT / "domain" / "tickets" / "commands.py").read_text(encoding="utf-8")
    submit_signature = re.search(
        r"async def submit\(\s*self,\s*request: CommandRequest,\s*principal: PrincipalContext",
        source,
    )
    assert submit_signature is not None, "CommandService.submit 必须显式接收 principal"


# ---------------------------------------------------------------------------
# 验收标准 7：5 条拒绝率 = 100%（不存在任一组合被放行）
# ---------------------------------------------------------------------------
async def test_every_gate_violation_is_rejected(db_session: AsyncSession) -> None:
    """把所有「踩线」组合跑一遍，逐个断言被拒；再跑一次全通过的组合断言放行。

    拒绝率 100% 的含义是：**任何一条被违反都必然被拦住**，而不是「大部分被拦住」。
    """
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    stranger = await _make_principal(db_session)

    violations: list[tuple[str, bool]] = []

    # 1. 非 owner
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_verification(db_session, ticket_id=ticket_id, overall=PASS)
    await _make_pr(db_session, ticket_id=ticket_id)
    violations.append(("非模块 owner", await _rejects(db_session, ticket_id, stranger)))

    # 2. 暂存意见
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_opinion(db_session, ticket_id=ticket_id, author=owner.id, status=STATUS_DRAFT)
    await _make_verification(db_session, ticket_id=ticket_id, overall=PASS)
    await _make_pr(db_session, ticket_id=ticket_id)
    violations.append(("存在暂存意见", await _rejects(db_session, ticket_id, module_owner)))

    # 3. 验证结论不是 PASS（FAIL 与 UNVERIFIABLE 各算一组）
    for overall in ("FAIL", "UNVERIFIABLE"):
        ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
        await _make_verification(db_session, ticket_id=ticket_id, overall=overall)
        await _make_pr(db_session, ticket_id=ticket_id)
        violations.append(
            (f"验证结论 {overall}", await _rejects(db_session, ticket_id, module_owner))
        )

    # 4. PR 状态不是 open / 已外部合入
    for state, external_merge in (("closed", False), (OPEN_PR_STATE, True)):
        ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
        await _make_verification(db_session, ticket_id=ticket_id, overall=PASS)
        await _make_pr(db_session, ticket_id=ticket_id, state=state, external_merge=external_merge)
        violations.append(
            (
                f"PR 状态 {state}/外部合入 {external_merge}",
                await _rejects(db_session, ticket_id, module_owner),
            )
        )

    # 5. 合入子状态机不在起始态
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_verification(db_session, ticket_id=ticket_id, overall=PASS)
    await _make_pr(db_session, ticket_id=ticket_id, merge_state="MERGING")
    violations.append(
        ("合入子状态机不在起始态", await _rejects(db_session, ticket_id, module_owner))
    )

    rejected = [label for label, was_rejected in violations if was_rejected]
    assert len(rejected) == len(violations), (
        f"存在被放行的组合：{[label for label, ok in violations if not ok]}"
    )

    # 正向对照：全部条件满足时必须放行，否则「拒绝率 100%」是靠全拒实现的
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    await _make_verification(db_session, ticket_id=ticket_id, overall=PASS)
    await _make_pr(db_session, ticket_id=ticket_id)
    accepted = await _submit_merge(db_session, ticket_id, module_owner)
    assert accepted.resulting_status == "已完成"


async def _rejects(
    session: AsyncSession, ticket_id: uuid.UUID, principal: PrincipalContext
) -> bool:
    try:
        await _submit_merge(session, ticket_id, principal)
    except DomainError:
        return True
    return False
