"""轮次级接口（design §3.2.4）—— **不改变工单状态，不进入命令集**。

``POST /api/v1/tickets/{id}/rounds/{round}/rerun`` —— 仅重跑验证（AC-14）。

服务端保证：同一 commit 重跑固定用例；不产生新 commit、不开新 round、不写代码。
校验：请求后 ``git rev-parse HEAD`` 不变、``ticket_rounds.head_commit`` 不变、
沙箱写审计日志无写操作。

「重跑」的**执行端**（跑固定用例的那一端）由宿主注入（``app.state.verification_runner``）——
接入层不自己去连 CI 平台。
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
from forgepilot.orchestration.verify.service import VerificationService

router = APIRouter(tags=["rounds"])


@router.post("/tickets/{ticket_id}/rounds/{round_no}/rerun")
async def rerun_verification(
    ticket_id: uuid.UUID,
    round_no: int,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """仅重跑验证：同一提交上重跑固定用例，就地更新那一轮的结论。"""
    async with session_scope(request.app.state.session_factory) as session:
        await require_ticket_access(session, principal, ticket_id)
        runner = getattr(request.app.state, "verification_runner", None)
        if runner is None:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "DEPENDENCY_UNAVAILABLE",
                    "message": "重跑执行端未配置",
                    "details": {"ticket_id": str(ticket_id), "round": round_no},
                },
            )
        outcome = await VerificationService(session).rerun(
            ticket_id=ticket_id,
            round_no=round_no,
            runner=runner,
        )
    return envelope(outcome.to_payload())


__all__ = ["router"]
