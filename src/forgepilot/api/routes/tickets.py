"""工单查询接口（design §3.3 查询接口）。

**权限过滤写在 SQL 里**（见 :mod:`forgepilot.domain.tickets.queries`）——
越权单据不得出现在分页结果中，也不能通过 ``items`` 长度或 ``has_more``
泄露其数量（EDGE-19）。

单个资源不可见时一律返回 **404 而不是 403** —— 403 等于告诉调用方
「这张单存在，只是你没权限」，泄露了资源存在性（design §5.7 ①）。
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from forgepilot.adapters.db.session import session_scope
from forgepilot.api.auth.guards import require_ticket_access
from forgepilot.api.routes.authz import current_principal
from forgepilot.api.routes.pagination import (
    InvalidPaginationError,
    envelope,
    page_payload,
    parse_cursor,
    resolve_limit,
)
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.tickets.queries import (
    OWNERS,
    TABS,
    InvalidQueryError,
    TicketListQuery,
    get_ticket_detail,
    get_ticket_triage,
    list_ticket_events,
    list_ticket_rounds,
    list_tickets,
)

router = APIRouter(tags=["tickets"])


def _bad_request(message: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"code": "INVALID_PARAM", "message": message, "details": {}},
    )


@router.get("/tickets")
async def read_tickets(
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
    tab: Annotated[str, Query(description="页签")] = "全部",
    module: Annotated[str | None, Query()] = None,
    q: Annotated[str | None, Query(description="工单号或标题")] = None,
    owner: Annotated[str, Query(description="我 / 模块 / 全部")] = "我",
    cursor: Annotated[str | None, Query()] = None,
    limit: Annotated[int | None, Query()] = None,
) -> dict[str, Any]:
    """工单列表。

    空结果返回 ``items: []`` 与 ``has_more: false``，**不返回错误**。
    """
    try:
        resolved_limit = resolve_limit(limit)
        parsed_cursor = parse_cursor(cursor)
    except InvalidPaginationError as exc:
        raise _bad_request(str(exc)) from exc
    if tab not in TABS:
        raise _bad_request(f"未知页签 {tab}")
    if owner not in OWNERS:
        raise _bad_request(f"未知 owner 取值 {owner}")

    async with session_scope(request.app.state.session_factory) as session:
        try:
            page = await list_tickets(
                session,
                principal,
                TicketListQuery(
                    tab=tab,
                    module=module,
                    keyword=q,
                    owner=owner,
                    cursor=parsed_cursor,
                    limit=resolved_limit,
                ),
            )
        except InvalidQueryError as exc:
            raise _bad_request(str(exc)) from exc
    return envelope(page_payload(page))


@router.get("/tickets/{ticket_id}")
async def read_ticket(
    ticket_id: uuid.UUID,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """工单详情 + 当前状态 + 进展。"""
    async with session_scope(request.app.state.session_factory) as session:
        await require_ticket_access(session, principal, ticket_id)
        detail = await get_ticket_detail(session, ticket_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="资源不存在")
    return envelope(detail.to_payload())


@router.get("/tickets/{ticket_id}/events")
async def read_ticket_events(
    ticket_id: uuid.UUID,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """工单的事件流，按发生时间正序。"""
    async with session_scope(request.app.state.session_factory) as session:
        await require_ticket_access(session, principal, ticket_id)
        events = await list_ticket_events(session, ticket_id)
    return envelope([event.to_payload() for event in events])


@router.get("/tickets/{ticket_id}/rounds")
async def read_ticket_rounds(
    ticket_id: uuid.UUID,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """工单的轮次列表（AC-05）。"""
    async with session_scope(request.app.state.session_factory) as session:
        await require_ticket_access(session, principal, ticket_id)
        rounds = await list_ticket_rounds(session, ticket_id)
    return envelope([item.to_payload() for item in rounds])


@router.get("/tickets/{ticket_id}/triage")
async def read_ticket_triage(
    ticket_id: uuid.UUID,
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
) -> dict[str, Any]:
    """初筛结论与缺口清单。"""
    async with session_scope(request.app.state.session_factory) as session:
        await require_ticket_access(session, principal, ticket_id)
        triage = await get_ticket_triage(session, ticket_id)
    if triage is None:
        raise HTTPException(status_code=404, detail="资源不存在")
    return envelope(triage)
