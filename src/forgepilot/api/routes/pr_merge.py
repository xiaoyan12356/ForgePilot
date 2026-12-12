"""合入接口（design §1.4.3 评审与合入链路）。

两个接口：

- ``POST /prs/{id}/merge`` —— **人点了「同意合入」**。闸门 5 条全过才受理，
  受理后**异步**执行合入（不阻塞请求至合入完成）。
- ``POST /prs/{id}/sync-merge-status`` —— 回读平台侧状态（EDGE-13：PR 被人在
  Git 平台侧直接合入）。

X4 红线：合入**只能由人发起**。这里没有任何后台自动发起合入的入口。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, Field

from forgepilot.adapters.db.session import session_scope
from forgepilot.api.auth.guards import require_ticket_access
from forgepilot.api.routes.authz import current_principal
from forgepilot.api.routes.pagination import envelope
from forgepilot.domain.authz.capabilities import CAN_MERGE, PrincipalContext
from forgepilot.domain.delivery.merge import MergeService
from forgepilot.domain.delivery.pr import PrService

router = APIRouter(tags=["pr-merge"])


class MergeStatusBody(BaseModel):
    """平台侧观察到的 PR 状态。

    由 webhook 携带，或由轮询作业（:mod:`forgepilot.workers.merge_sync`）读回后传入。
    """

    state: str = Field(description="平台侧 PR 状态：open / merged / closed")
    merged_by: uuid.UUID | None = None
    merged_at: datetime | None = None


@router.post("/prs/{pr_id}/merge", status_code=status.HTTP_202_ACCEPTED)
async def request_merge(
    pr_id: uuid.UUID,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """受理一次合入请求（**异步受理**：返回受理凭据，不等合入跑完）。"""
    async with session_scope(request.app.state.session_factory) as session:
        accepted = await MergeService(session).request_merge(pr_id=pr_id, principal=principal)
    return envelope(accepted.to_payload())


@router.post("/prs/{pr_id}/sync-merge-status")
async def sync_merge_status(
    pr_id: uuid.UUID,
    payload: MergeStatusBody,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """回读外部合入（EDGE-13）：平台说已合入 → 回写并把工单置为已完成。

    权限口径是 **can_merge**（该单所属模块的 owner）而不是 can_view ——
    这个端点由 webhook / 轮询触发，报告的是「这张单能不能合入」，按可见性判会
    把模块 owner 挡在门外（can_view 只认负责人 / 代理人，design §3.1.2）。
    """
    async with session_scope(request.app.state.session_factory) as session:
        ref = await PrService(session).get(pr_id)
        await require_ticket_access(session, principal, ref.ticket_id, action=CAN_MERGE)
        outcome = await MergeService(session).sync_external(
            pr_id=pr_id,
            state=payload.state,
            merged_by=payload.merged_by,
            merged_at=payload.merged_at,
        )
    return envelope(outcome.to_payload())


__all__ = ["MergeStatusBody", "router"]
