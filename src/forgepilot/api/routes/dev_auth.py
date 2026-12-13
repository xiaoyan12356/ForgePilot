"""开发登录（**仅本地演示用**，默认不注册）。

SSO 回调（``POST /auth/sso/callback``）尚未落地，前端登录页只能用占位令牌，
而占位串后端不认 —— 于是本地根本登不进去。本接口补上这条临时通路：
拿**库里已有**的主体换一张真令牌。

两条硬约束：

1. **默认关闭** —— 只有显式设了 ``FORGEPILOT_DEV_LOGIN=1`` 才注册这条路由。
   忘了关的话，它就是一个公开的认证旁路。
2. **它不能凭空造出高权限主体** —— 只给**已存在**的主体签令牌，签出来的令牌
   能做什么，仍由能力判定（design §3.1.2）说了算。

真实部署里 SSO 回调落地后，这条路由就该删掉。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from forgepilot.adapters.db.models import Principal
from forgepilot.adapters.db.session import session_scope
from forgepilot.api.auth.tokens import issue_token
from forgepilot.api.routes.pagination import envelope

router = APIRouter(tags=["dev-auth"])

#: 启用开关的环境变量
DEV_LOGIN_ENV = "FORGEPILOT_DEV_LOGIN"


class DevLoginBody(BaseModel):
    """开发登录请求 —— 按主体名换取令牌。"""

    name: str = Field(min_length=1, description="库里已存在的主体名")


@router.post("/auth/dev-login")
async def dev_login(payload: DevLoginBody, request: Request) -> dict[str, Any]:
    """给一个**已存在**的主体签一张访问令牌。"""
    async with session_scope(request.app.state.session_factory) as session:
        principal = (
            await session.execute(select(Principal).where(Principal.name == payload.name).limit(1))
        ).scalar_one_or_none()
        if principal is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "PRINCIPAL_NOT_FOUND",
                    "message": f"库里没有叫「{payload.name}」的主体",
                    "details": {"name": payload.name},
                },
            )
        token = issue_token(principal.id)

    return envelope(
        {
            "token": token.token,
            "token_type": token.token_type,
            "expires_at": datetime.fromtimestamp(token.expires_at, tz=UTC).isoformat(),
            "principal_id": str(principal.id),
            "principal_name": principal.name,
        }
    )


__all__ = ["DEV_LOGIN_ENV", "DevLoginBody", "router"]
