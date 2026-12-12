"""PR 导领接口（design §3.3 ``GET /prs/{id}/review``）。

PR 导领页要一次拿到四部分数据（design §4.3）：修前/修后对比、回归结果、覆盖缺口、
已锚定意见 —— 拆成四个接口会让前端自己拼，拼出来的版本可能不一致。
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from forgepilot.adapters.db.session import session_scope
from forgepilot.api.auth.guards import require_ticket_access
from forgepilot.api.routes.authz import current_principal
from forgepilot.api.routes.pagination import envelope
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.delivery.pr import PrService

router = APIRouter(tags=["prs"])


@router.get("/prs/{pr_id}/review")
async def read_pr_review(
    pr_id: uuid.UUID,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """读一份 PR 的导领数据包。"""
    async with session_scope(request.app.state.session_factory) as session:
        service = PrService(session)
        ref = await service.get(pr_id)
        # 权限按工单判 —— PR 的可见性继承它所属的工单
        await require_ticket_access(session, principal, ref.ticket_id)
        bundle = await service.review_bundle(pr_id)
    return envelope(bundle)


__all__ = ["router"]
