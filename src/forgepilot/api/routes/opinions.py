"""意见接口（design §3.3 查询接口）。"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from forgepilot.adapters.db.session import session_scope
from forgepilot.api.auth.guards import require_ticket_access
from forgepilot.api.routes.authz import current_principal
from forgepilot.api.routes.pagination import envelope
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.review.opinions import (
    ANCHOR_NONE,
    ANCHOR_TYPES,
    InvalidAnchorError,
    OpinionDraft,
    list_opinions,
    submit_opinion,
    to_payload,
)

router = APIRouter(tags=["opinions"])


class OpinionCreateRequest(BaseModel):
    """提交意见的请求体。"""

    body: str
    anchor_type: str = ANCHOR_NONE
    anchor: dict[str, Any] | None = None
    round_no: int | None = None
    pr_id: str | None = None
    as_draft: bool = Field(default=False, description="存为草稿而非直接提交")


@router.post("/tickets/{ticket_id}/opinions")
async def create_opinion(
    ticket_id: uuid.UUID,
    payload: OpinionCreateRequest,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """提交一条意见。

    意见**不阻塞任务**：不改变工单状态、不改变任务状态、不新建工单（INV-4）。
    """
    async with session_scope(request.app.state.session_factory) as session:
        await require_ticket_access(session, principal, ticket_id)
        try:
            opinion = await submit_opinion(
                session,
                OpinionDraft(
                    ticket_id=ticket_id,
                    author_principal_id=principal.id,
                    body=payload.body,
                    anchor_type=payload.anchor_type,
                    anchor=payload.anchor,
                    round_no=payload.round_no,
                    pr_id=uuid.UUID(payload.pr_id) if payload.pr_id else None,
                    as_draft=payload.as_draft,
                ),
            )
        except InvalidAnchorError as exc:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "INVALID_PARAM",
                    "message": str(exc),
                    "details": {"anchor_type": payload.anchor_type},
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return envelope(to_payload(opinion))


@router.get("/tickets/{ticket_id}/opinions")
async def read_opinions(
    ticket_id: uuid.UUID,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
    round_no: Annotated[int | None, Query()] = None,
) -> dict[str, Any]:
    """列出工单上的意见。"""
    async with session_scope(request.app.state.session_factory) as session:
        await require_ticket_access(session, principal, ticket_id)
        opinions = await list_opinions(session, ticket_id=ticket_id, round_no=round_no)
    return envelope([to_payload(opinion) for opinion in opinions])


__all__ = ["ANCHOR_TYPES", "router"]
