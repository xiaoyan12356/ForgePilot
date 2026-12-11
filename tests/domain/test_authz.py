"""Task 6 验收：动作能力判定（5 类主体 × 3 个能力 = 15 种组合）。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Principal, Ticket
from forgepilot.api.auth.guards import ResourceNotVisibleError, require_ticket_access
from forgepilot.domain.authz.capabilities import (
    CAN_MERGE,
    CAN_START_REPAIR,
    CAN_VIEW,
    REPAIR_PERMISSION_GROUP,
    CapabilityEvaluator,
    PrincipalContext,
)

REPAIR_GROUP = REPAIR_PERMISSION_GROUP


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
    deputy: uuid.UUID | None = None,
    module_owner: uuid.UUID | None = None,
) -> uuid.UUID:
    ticket_id = uuid.uuid4()
    await session.execute(
        insert(Ticket).values(
            id=ticket_id,
            ticket_no=f"FP-{ticket_id.hex[:8]}",
            title="测试工单",
            module="模块",
            status="待评审",
            owner_principal_id=owner,
            deputy_principal_id=deputy,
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


# ---------------------------------------------------------------------------
# 验收标准 2/3/4：三条能力规则
# ---------------------------------------------------------------------------
async def test_can_view_owner_and_deputy(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    deputy = await _make_principal(db_session)
    other = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, deputy=deputy.id)

    evaluator = CapabilityEvaluator(db_session)
    for principal, expected in ((owner, True), (deputy, True), (other, False)):
        decision = await evaluator.check(
            principal=principal,
            resource_type="ticket",
            resource_id=ticket_id,
            action=CAN_VIEW,
        )
        assert decision.allowed is expected, f"{principal.id} 的 can_view 判定错误"


async def test_can_start_repair_requires_owner_and_group(
    db_session: AsyncSession,
) -> None:
    owner_in_group = await _make_principal(db_session, groups=[REPAIR_GROUP])
    owner_no_group = await _make_principal(db_session, groups=["other.group"])
    deputy_in_group = await _make_principal(db_session, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(db_session, owner=owner_in_group.id, deputy=deputy_in_group.id)

    evaluator = CapabilityEvaluator(db_session)
    cases = [
        (owner_in_group, True, "负责人且在权限组内"),
        (owner_no_group, False, "负责人但不在权限组内"),
        (deputy_in_group, False, "代理人不是负责人"),
    ]
    for principal, expected, label in cases:
        decision = await evaluator.check(
            principal=principal,
            resource_type="ticket",
            resource_id=ticket_id,
            action=CAN_START_REPAIR,
        )
        assert decision.allowed is expected, f"{label} 判定错误：{decision.reason}"


async def test_can_merge_module_owner_or_deputy(db_session: AsyncSession) -> None:
    module_owner = await _make_principal(db_session)
    deputy = await _make_principal(db_session)
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(
        db_session,
        owner=owner.id,
        deputy=deputy.id,
        module_owner=module_owner.id,
    )

    evaluator = CapabilityEvaluator(db_session)
    for principal, expected in ((module_owner, True), (deputy, True), (owner, False)):
        decision = await evaluator.check(
            principal=principal,
            resource_type="ticket",
            resource_id=ticket_id,
            action=CAN_MERGE,
        )
        assert decision.allowed is expected, f"{principal.id} 的 can_merge 判定错误"


# ---------------------------------------------------------------------------
# 验收标准 7：离职账号对全部资源判定为不允许
# ---------------------------------------------------------------------------
async def test_inactive_principal_is_denied_everything(
    db_session: AsyncSession,
) -> None:
    owner = await _make_principal(db_session, groups=[REPAIR_GROUP])
    ticket_id = await _make_ticket(db_session, owner=owner.id)

    resigned = PrincipalContext(id=owner.id, groups=(REPAIR_GROUP,), active=False)
    evaluator = CapabilityEvaluator(db_session)
    for action in (CAN_VIEW, CAN_START_REPAIR, CAN_MERGE):
        decision = await evaluator.check(
            principal=resigned,
            resource_type="ticket",
            resource_id=ticket_id,
            action=action,
        )
        assert decision.allowed is False
        assert "离职" in decision.reason


# ---------------------------------------------------------------------------
# 验收标准 1/8：接口形态与 15 种组合全覆盖
# ---------------------------------------------------------------------------
async def test_fifteen_subject_action_combinations(
    db_session: AsyncSession,
) -> None:
    """5 类主体 × 3 个能力 = 15 种判定组合。"""
    owner = await _make_principal(db_session, groups=[REPAIR_GROUP])
    deputy = await _make_principal(db_session, groups=[REPAIR_GROUP])
    module_owner = await _make_principal(db_session)
    reviewer = await _make_principal(db_session)
    resigned = await _make_principal(db_session, active=False)

    ticket_id = await _make_ticket(
        db_session,
        owner=owner.id,
        deputy=deputy.id,
        module_owner=module_owner.id,
    )

    subjects = {
        "工单负责人": owner,
        "代理负责人": deputy,
        "模块 owner": module_owner,
        "评审人组普通成员": reviewer,
        "已离职账号": resigned,
    }
    evaluator = CapabilityEvaluator(db_session)

    checked = 0
    for subject_name, principal in subjects.items():
        for action in (CAN_VIEW, CAN_START_REPAIR, CAN_MERGE):
            decision = await evaluator.check(
                principal=principal,
                resource_type="ticket",
                resource_id=ticket_id,
                action=action,
            )
            checked += 1
            assert isinstance(decision.allowed, bool)
            assert decision.reason, f"{subject_name}/{action} 缺少理由"
    assert checked == 15


async def test_check_returns_allowed_and_reason(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id)
    evaluator = CapabilityEvaluator(db_session)
    decision = await evaluator.check(
        principal=owner,
        resource_type="ticket",
        resource_id=ticket_id,
        action=CAN_VIEW,
    )
    payload = decision.to_payload()
    assert payload["allowed"] is True
    assert payload["reason"]
    assert payload["action"] == CAN_VIEW


async def test_batch_check(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    stranger = await _make_principal(db_session)
    first = await _make_ticket(db_session, owner=owner.id)
    second = await _make_ticket(db_session, owner=stranger.id)
    evaluator = CapabilityEvaluator(db_session)
    decisions = await evaluator.check_many(
        principal=owner,
        resource_type="ticket",
        resource_ids=[first, second],
        action=CAN_VIEW,
    )
    assert [d.allowed for d in decisions] == [True, False]


async def test_unknown_action_is_denied(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id)
    evaluator = CapabilityEvaluator(db_session)
    decision = await evaluator.check(
        principal=owner,
        resource_type="ticket",
        resource_id=ticket_id,
        action="can_do_anything",
    )
    assert decision.allowed is False


# ---------------------------------------------------------------------------
# 验收标准 5：不可见资源按 404 处理，不泄露存在性
# ---------------------------------------------------------------------------
async def test_invisible_resource_returns_404(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session)
    stranger = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id)

    with pytest.raises(ResourceNotVisibleError) as exc_info:
        await require_ticket_access(db_session, stranger, ticket_id)
    assert exc_info.value.status_code == 404

    # 不存在的资源同样是 404 —— 调用方无法区分「不存在」与「没权限」
    with pytest.raises(ResourceNotVisibleError):
        await require_ticket_access(db_session, stranger, uuid.uuid4())


async def test_visible_action_without_permission_returns_403(
    db_session: AsyncSession,
) -> None:
    """资源可见但动作无权 → 403（区别于「资源不可见」的 404）。"""
    owner = await _make_principal(db_session)
    module_owner = await _make_principal(db_session)
    ticket_id = await _make_ticket(db_session, owner=owner.id, module_owner=module_owner.id)
    with pytest.raises(HTTPException) as exc_info:
        await require_ticket_access(db_session, owner, ticket_id, action=CAN_MERGE)
    assert exc_info.value.status_code == 403


async def test_summary_reports_capabilities(db_session: AsyncSession) -> None:
    owner = await _make_principal(db_session, groups=[REPAIR_GROUP])
    evaluator = CapabilityEvaluator(db_session)
    summary = await evaluator.summary(owner)
    assert summary == {CAN_VIEW: True, CAN_START_REPAIR: True, CAN_MERGE: True}

    plain = await _make_principal(db_session)
    summary = await evaluator.summary(plain)
    assert summary[CAN_START_REPAIR] is False


def _unused(*args: Any) -> None:  # pragma: no cover
    return None
