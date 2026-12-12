"""站内消息接口（design §3.3 的 ``GET /notifications``）。

**只返回当前主体自己的消息** —— 收件人条件写在 SQL 里，不在应用层后置过滤
（见 :mod:`forgepilot.domain.notify.queries`）。

未读数是**全量**的，不受分页影响：若用当前页的条数推算，翻到第二页时未读数
会突然变小，用户会以为自己读完了。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from forgepilot.adapters.db.session import session_scope
from forgepilot.api.routes.authz import current_principal
from forgepilot.api.routes.pagination import envelope, resolve_limit
from forgepilot.domain.authz.capabilities import PrincipalContext
from forgepilot.domain.notify.queries import list_notifications

router = APIRouter(tags=["notifications"])


@router.get("/notifications")
async def read_notifications(
    request: Request,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
    limit: Annotated[int | None, Query()] = None,
    unread_only: Annotated[bool, Query(description="只看未读")] = False,
) -> dict[str, Any]:
    """站内消息列表与未读数。

    空结果返回 ``items: []`` 与 ``unread: 0``，**不返回错误**。
    """
    resolved_limit = resolve_limit(limit)
    async with session_scope(request.app.state.session_factory) as session:
        page = await list_notifications(
            session,
            principal.id,
            limit=resolved_limit,
            unread_only=unread_only,
        )
    return envelope(page.to_payload())
