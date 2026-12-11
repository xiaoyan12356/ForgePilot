"""工单命令集接口（design §3.2，唯一的工单写入口）。

``POST /api/v1/tickets/{ticket_id}/commands`` —— 客户端只能发 5 个**命名命令**，
请求体里**没有** ``target_status``（EDGE-26、D12）。目标状态由服务端按转换表
决定（design §2.3.1b）。

响应 ``202 Accepted``，体是 design §3.2.1 的契约。
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel, ConfigDict, Field

from forgepilot.adapters.db.session import session_scope
from forgepilot.api.routes.authz import current_principal
from forgepilot.api.routes.pagination import envelope
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.tickets.commands import CommandRequest, CommandService

router = APIRouter(tags=["commands"])


class CommandBody(BaseModel):
    """命令请求体。

    ``extra="allow"`` 是为了**显式**识别 ``target_status`` 并回 400
    ``INVALID_COMMAND``（design §3.2.1）—— 若用 ``forbid``，Pydantic 会先回 422，
    错误码就不是设计规定的那一个了。
    """

    model_config = ConfigDict(extra="allow")

    command: str
    params: dict[str, Any] = Field(default_factory=dict)


@router.post(
    "/tickets/{ticket_id}/commands",
    status_code=status.HTTP_202_ACCEPTED,
)
async def submit_command(
    ticket_id: uuid.UUID,
    payload: CommandBody,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """受理一条工单命令。"""
    params = dict(payload.params)
    extra = payload.model_extra or {}
    if "target_status" in extra:
        params["target_status"] = extra["target_status"]

    async with session_scope(request.app.state.session_factory) as session:
        accepted = await CommandService(session).submit(
            CommandRequest(
                ticket_id=ticket_id,
                command=payload.command,
                params=params,
            ),
            principal,
        )
    return envelope(accepted.to_payload())


__all__ = ["CommandBody", "router"]
