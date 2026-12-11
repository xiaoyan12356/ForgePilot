"""任务查询接口（design §3.3 查询接口）。

任务的可见性取决于**所属工单**—— 能看这张单就能看它的任务，看不见就一律 404。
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
from forgepilot.domain.tasks.queries import get_task, get_task_ticket_id

router = APIRouter(tags=["tasks"])


@router.get("/tasks/{task_id}")
async def read_task(
    task_id: uuid.UUID,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """任务状态、当前步骤与环境。"""
    async with session_scope(request.app.state.session_factory) as session:
        ticket_id = await get_task_ticket_id(session, task_id)
        if ticket_id is None:
            raise HTTPException(status_code=404, detail="资源不存在")
        await require_ticket_access(session, principal, ticket_id)
        task = await get_task(session, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="资源不存在")
    return envelope(task.to_payload())
