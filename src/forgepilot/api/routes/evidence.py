"""证据包读接口（design §3.3 ``GET /tickets/{id}/rounds/{round}/evidence``）。

返回的是证据包的**元数据与指针**：产物走对象存储直链，不把大对象穿过 API
（design §4.3 / AC-06 的首屏 P95 < 2s）。
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request

from forgepilot.adapters.db.session import session_scope
from forgepilot.api.auth.guards import require_ticket_access
from forgepilot.api.routes.authz import current_principal
from forgepilot.api.routes.pagination import envelope
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.delivery.evidence import EvidenceService

router = APIRouter(tags=["evidence"])


@router.get("/tickets/{ticket_id}/rounds/{round_no}/evidence")
async def read_evidence(
    ticket_id: uuid.UUID,
    round_no: int,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """读一轮的证据包。

    证据包**不存在**时 404；**存在但有缺失的 section** 时照常返回 ——
    缺失的 section 带 ``MISSING`` 标记，只是不计入「内容齐全」。
    """
    async with session_scope(request.app.state.session_factory) as session:
        await require_ticket_access(session, principal, ticket_id)
        snapshot = await EvidenceService(session).read(ticket_id=ticket_id, round_no=round_no)
    if snapshot is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "EVIDENCE_NOT_FOUND",
                "message": "这一轮还没有物化证据包",
                "details": {"ticket_id": str(ticket_id), "round": round_no},
            },
        )
    return envelope(snapshot.to_payload())


__all__ = ["router"]
