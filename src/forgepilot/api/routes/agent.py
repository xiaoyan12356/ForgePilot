"""M9 的对话接口（design §3.3）。

- ``POST /api/v1/agent/sessions`` —— 新建会话（可携带上下文工单 id）
- ``GET  /api/v1/agent/sessions`` —— 会话列表（跨会话定位的来源）
- ``GET  /api/v1/agent/sessions/{id}`` —— 会话详情与已确认的意图/范围
- ``POST /api/v1/agent/sessions/{id}/messages`` —— 发消息，返回
  ``reply`` / ``cards`` / ``pending_confirmation`` / ``actions``

**M9 不发起命令**（R5 / AC-16）：``pending_confirmation`` 非空时前端必须先渲染
确认 UI，命令由人确认后走命令集接口（§3.2）发出。
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from forgepilot.adapters.db.session import session_scope
from forgepilot.agent.planner import AgentReply, IntentPlanner
from forgepilot.agent.session import ROLE_USER, SessionService
from forgepilot.api.routes.authz import current_principal
from forgepilot.api.routes.pagination import envelope
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.tickets.commands import CommandRequest, CommandService

router = APIRouter(tags=["agent"])


class CreateSessionBody(BaseModel):
    """建会话时携带的上下文。"""

    context_ticket_ids: list[uuid.UUID] = Field(default_factory=list)


class MessageBody(BaseModel):
    """一条用户消息。

    ``confirmation`` 是人**确认之后**回传的确认项 —— 有它才说明「人点了同意」，
    M9 才可以把命令交给命令集接口。没有它就只有建议，绝不执行（R5 / AC-16）。
    """

    body: str = Field(min_length=1)
    confirmation: dict[str, Any] | None = None


@router.post("/agent/sessions")
async def create_session(
    payload: CreateSessionBody,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """新建会话。"""
    async with session_scope(request.app.state.session_factory) as session:
        record = await SessionService(session).create(
            principal_id=principal.id,
            context_ticket_ids=payload.context_ticket_ids,
        )
    return envelope(record.to_payload())


@router.get("/agent/sessions")
async def list_sessions(
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """当前用户的会话列表。"""
    async with session_scope(request.app.state.session_factory) as session:
        records = await SessionService(session).list(principal_id=principal.id)
    return envelope([record.to_payload() for record in records])


@router.get("/agent/sessions/{session_id}")
async def read_session(
    session_id: uuid.UUID,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """会话详情与已确认的意图/范围。"""
    async with session_scope(request.app.state.session_factory) as session:
        record = await SessionService(session).get(principal_id=principal.id, session_id=session_id)
    if record is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "SESSION_NOT_FOUND",
                "message": "会话不存在",
                "details": {"session_id": str(session_id)},
            },
        )
    return envelope(record.to_payload())


@router.post("/agent/sessions/{session_id}/messages")
async def send_message(
    session_id: uuid.UUID,
    payload: MessageBody,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """发一条消息，返回 ``reply`` / ``cards`` / ``pending_confirmation`` / ``actions``。

    **M9 不发起任何命令** —— ``pending_confirmation`` 非空时由前端渲染确认 UI，
    人确认后走命令集接口。
    """
    async with session_scope(request.app.state.session_factory) as session:
        sessions = SessionService(session)
        record = await sessions.get(principal_id=principal.id, session_id=session_id)
        if record is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "SESSION_NOT_FOUND",
                    "message": "会话不存在",
                    "details": {"session_id": str(session_id)},
                },
            )

        history = await sessions.list(principal_id=principal.id)
        history_ticket_ids = [
            ticket_id
            for other in history
            if other.id != record.id
            for ticket_id in other.context_ticket_ids
        ]

        planner = IntentPlanner(
            session,
            classifier=getattr(request.app.state, "intent_classifier", None),
        )

        if payload.confirmation is not None:
            # 人已经确认 → 才把命令交给**命令集**（M2）。M9 自己不实现任何
            # 业务动作，写副作用全部落在 M2 那一侧（AC-16）。
            reply = await _execute_confirmation(
                session, principal=principal, confirmation=payload.confirmation
            )
        else:
            reply = await planner.plan(
                principal=principal,
                message=payload.body,
                context_ticket_ids=record.context_ticket_ids,
                history_ticket_ids=history_ticket_ids,
            )

        await sessions.append_message(
            principal_id=principal.id,
            session_id=session_id,
            role=ROLE_USER,
            body=payload.body,
        )
    return envelope(reply.to_payload())


async def _execute_confirmation(
    session: Any,
    *,
    principal: PrincipalContext,
    confirmation: dict[str, Any],
) -> AgentReply:
    """人确认之后，把命令交给**命令集**执行。

    M9 自己不实现业务动作 —— 写副作用全部落在 M2 命令集那一侧（AC-16）。
    """
    ticket_id = uuid.UUID(str(confirmation["ticket_id"]))
    command = str(confirmation["command"])
    params = dict(confirmation.get("params") or {})
    accepted = await CommandService(session).submit(
        CommandRequest(ticket_id=ticket_id, command=command, params=params),
        principal,
    )
    return AgentReply(
        reply=f"已受理 {command}，工单现在是「{accepted.resulting_status}」。",
        cards=(),
        actions=({"kind": command, "ticket_id": str(ticket_id)},),
    )


__all__ = ["CreateSessionBody", "MessageBody", "router"]
