"""资源访问守卫。

**不可见的资源一律返回 404，而不是 403** —— 返回 403 等于告诉调用方
「这张单存在，只是你没权限」，泄露了资源存在性（design §5.7 ①）。

判定与守卫分离：判定逻辑在 ``domain/authz``，守卫只负责把判定结果翻译成 HTTP 语义，
这样查询接口（Task 12）与命令接口（Task 13）共用同一套语义。
"""

from __future__ import annotations

import uuid

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.domain.authz.capabilities import (
    CAN_MERGE,
    CAN_START_REPAIR,
    CAN_VIEW,
    CapabilityEvaluator,
    PrincipalContext,
)


class ResourceNotVisibleError(HTTPException):
    """资源不可见 —— 语义上与「不存在」不可区分。"""

    def __init__(self, resource_id: uuid.UUID | str | None = None) -> None:
        super().__init__(status_code=404, detail="资源不存在")


async def require_ticket_access(
    session: AsyncSession,
    principal: PrincipalContext,
    ticket_id: uuid.UUID,
    *,
    action: str = CAN_VIEW,
) -> None:
    """要求当前主体对这张工单有指定能力，否则抛 404 / 403。

    - 资源不存在或**不可见** → 404（不泄露存在性）
    - 资源可见但**动作无权** → 403 ``FORBIDDEN_NOT_OWNER``（如非模块 owner 想合入）
    """
    evaluator = CapabilityEvaluator(session)
    decision = await evaluator.check(
        principal=principal,
        resource_type="ticket",
        resource_id=ticket_id,
        action=action,
    )
    if decision.allowed:
        return
    if decision.reason == "资源不存在":
        raise ResourceNotVisibleError(ticket_id)
    if action == CAN_VIEW:
        raise ResourceNotVisibleError(ticket_id)
    raise HTTPException(
        status_code=403,
        detail={
            "code": "FORBIDDEN_NOT_OWNER",
            "message": decision.reason,
            "details": {"ticket_id": str(ticket_id), "action": action},
        },
    )


async def require_merge_permission(
    session: AsyncSession,
    principal: PrincipalContext,
    ticket_id: uuid.UUID,
) -> None:
    """合入 / 返修前置：必须是该单所属模块的 owner（design §3.2.3 第 1 条）。"""
    await require_ticket_access(session, principal, ticket_id, action=CAN_MERGE)


async def require_repair_permission(
    session: AsyncSession,
    principal: PrincipalContext,
    ticket_id: uuid.UUID,
) -> None:
    """开工前置：负责人且在权限组内（design §3.2.2）。"""
    await require_ticket_access(session, principal, ticket_id, action=CAN_START_REPAIR)
