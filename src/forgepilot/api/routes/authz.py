"""能力判定与当前用户接口（design §3.3 查询接口 / §3.1.2 认证与授权）。"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from forgepilot.adapters.db.session import session_scope
from forgepilot.api.auth.sso import load_principal_context
from forgepilot.api.auth.tokens import TokenError, extract_bearer, verify_token
from forgepilot.api.routes.pagination import envelope
from forgepilot.domain.authz.capabilities import (
    ACTIONS,
    CapabilityEvaluator,
    PrincipalContext,
)

router = APIRouter(tags=["authz"])


class AuthzCheckRequest(BaseModel):
    """单个判定请求。"""

    resource_type: str = "ticket"
    resource_id: str
    action: str


class AuthzBatchRequest(BaseModel):
    """批量判定请求。"""

    resource_type: str = "ticket"
    resource_ids: list[str] = Field(default_factory=list)
    action: str


async def current_principal(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> PrincipalContext:
    """从 ``Authorization: Bearer`` 解析当前主体。

    主体信息**每次请求都从库里读**，不在令牌里缓存权限 —— 离职或权限组变更
    在下一次请求就生效（EDGE-17）。
    """
    token = extract_bearer(authorization)
    if not token:
        raise HTTPException(status_code=401, detail="缺少访问令牌")
    try:
        claims = verify_token(token, expected_type="access")
    except TokenError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    async with session_scope(request.app.state.session_factory) as session:
        context = await load_principal_context(session, claims.subject)
    if context is None:
        raise HTTPException(status_code=401, detail="账号不存在")
    return context


@router.post("/authz/check")
async def check_capability(
    payload: AuthzCheckRequest,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
    request: Request,
) -> dict[str, Any]:
    """判定单个资源上的动作权限。"""
    try:
        resource_id = uuid.UUID(payload.resource_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="resource_id 非法") from exc

    async with session_scope(request.app.state.session_factory) as session:
        evaluator = CapabilityEvaluator(session)
        decision = await evaluator.check(
            principal=principal,
            resource_type=payload.resource_type,
            resource_id=resource_id,
            action=payload.action,
        )
    return envelope(decision.to_payload())


@router.post("/authz/check/batch")
async def check_capabilities_batch(
    payload: AuthzBatchRequest,
    principal: Annotated[PrincipalContext, Depends(current_principal)],
    request: Request,
) -> dict[str, Any]:
    """批量判定（列表页逐行标灰用）。"""
    resource_ids: list[uuid.UUID] = []
    for raw in payload.resource_ids:
        try:
            resource_ids.append(uuid.UUID(raw))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"resource_id 非法：{raw}") from exc

    async with session_scope(request.app.state.session_factory) as session:
        evaluator = CapabilityEvaluator(session)
        decisions = await evaluator.check_many(
            principal=principal,
            resource_type=payload.resource_type,
            resource_ids=resource_ids,
            action=payload.action,
        )
    return envelope([decision.to_payload() for decision in decisions])


@router.get("/me")
async def read_me(
    principal: Annotated[PrincipalContext, Depends(current_principal)],
    request: Request,
) -> dict[str, Any]:
    """当前用户与三个动作能力摘要。"""
    async with session_scope(request.app.state.session_factory) as session:
        evaluator = CapabilityEvaluator(session)
        summary = await evaluator.summary(principal)
    return envelope(
        {
            "principal_id": str(principal.id),
            "groups": list(principal.groups),
            "active": principal.active,
            "capabilities": summary,
            "available_actions": list(ACTIONS),
        }
    )
