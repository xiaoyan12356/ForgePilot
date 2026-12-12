"""任务续跑 / 改派接口（design §6.4 降级矩阵「可改派」，Task 19）。

``POST /tasks/{task_id}/resume`` —— 把「环境不可用」/「已熔断」的任务放回
队列等待重新派发，可指定改派到哪种执行环境。

**本模块不注册到 app.py**：路由装配由接入层负责（避免接入层与领域层
互相 import）。生产装配时在 ``app.py`` 里加一行
``app.include_router(task_resume_routes.router, prefix=API_PREFIX)``。

三条边界：

1. **可见性由所属工单决定**：能看这张单才能续跑它的任务，看不见一律 404。
2. **续跑不改轮次**：``round`` 是**同一轮**的编号，不是新轮次。
3. **幂等键**：写接口带 ``Idempotency-Key``（design §3.1.4），
   重复提交不会产生第二个任务。
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel

from forgepilot.adapters.db.session import session_scope
from forgepilot.api.auth.guards import require_ticket_access
from forgepilot.api.routes.authz import current_principal
from forgepilot.api.routes.pagination import envelope
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.tasks.queries import get_task_ticket_id
from forgepilot.workers.resume import ResumeService

router = APIRouter(tags=["tasks"])


class ResumeBody(BaseModel):
    """续跑请求体。"""

    #: 改派到哪种执行环境（``vm`` / ``local``）；不给则沿用原偏好
    env_type: str | None = None
    #: 改派到哪个具体环境；不给则由调度器按容量挑
    env_id: uuid.UUID | None = None


#: 空请求体 —— 请求体本身是可选的（不改派就续跑）
_EMPTY_BODY = ResumeBody()


@router.post("/tasks/{task_id}/resume")
async def resume_task(
    task_id: uuid.UUID,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
    payload: Annotated[ResumeBody, Body()] = _EMPTY_BODY,
) -> dict[str, Any]:
    """续跑一个任务（可改派执行环境）。"""
    async with session_scope(request.app.state.session_factory) as session:
        ticket_id = await get_task_ticket_id(session, task_id)
        if ticket_id is None:
            raise HTTPException(status_code=404, detail="资源不存在")
        await require_ticket_access(session, principal, ticket_id)
        report = await ResumeService(session).resume(
            task_id=task_id,
            env_type=payload.env_type,
            env_id=payload.env_id,
        )
    if not report.resumed:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "TASK_NOT_RESUMABLE",
                "message": report.detail,
                "details": {"task_id": str(task_id)},
            },
        )
    return envelope(report.to_payload())


__all__ = ["ResumeBody", "router"]
