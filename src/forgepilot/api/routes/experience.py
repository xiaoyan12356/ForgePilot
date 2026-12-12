"""经验条目的检索与人工采纳（design §3.3）。

- ``GET  /api/v1/agent/experience?q=`` —— 检索经验条目
- ``POST /api/v1/agent/experience/{id}/adopt`` —— **人工采纳**（不采纳则永不注入）

X10：v1 不做 RSI 自动生效 —— 采纳这一步只能由人点。
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from forgepilot.adapters.db.session import session_scope
from forgepilot.api.routes.authz import current_principal
from forgepilot.api.routes.pagination import envelope
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.experience.store import ExperienceStore

router = APIRouter(tags=["experience"])


@router.get("/agent/experience")
async def search_experience(
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
    q: Annotated[str | None, Query(description="按关键词检索经验正文")] = None,
    scope: Annotated[str | None, Query(description="按范围（模块）检索")] = None,
    state: Annotated[str | None, Query(description="按状态检索")] = None,
) -> dict[str, Any]:
    """检索经验条目。"""
    async with session_scope(request.app.state.session_factory) as session:
        entries = await ExperienceStore(session).search(keyword=q, scope=scope, state=state)
    return envelope([entry.to_payload() for entry in entries])


@router.post("/agent/experience/{entry_id}/adopt")
async def adopt_experience(
    entry_id: uuid.UUID,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """人工采纳一条经验 —— 采纳之后它才会被注入。"""
    async with session_scope(request.app.state.session_factory) as session:
        store = ExperienceStore(session)
        entry = await store.adopt(entry_id=entry_id, principal_id=principal.id)
    if entry is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "EXPERIENCE_NOT_FOUND",
                "message": "经验条目不存在",
                "details": {"entry_id": str(entry_id)},
            },
        )
    return envelope(entry.to_payload())


__all__ = ["router"]
