"""企业 SSO 回调与账号映射（design §2.3.6 / §5.1）。

身份唯一来源是企业 SSO：平台**不创建账号、不存密码**（X7 红线）。
``principals`` 只是 SSO 的只读镜像，按 ``external_id`` 对齐。

回调流程：

1. 用企业 IdP 换来的 code 调 IdP 校验身份 → 拿到 ``external_id`` / 姓名 / 权限组
2. 按 ``external_id`` 找或建 ``principals`` 镜像行（**只读同步**）
3. 签发 access token + refresh token 返回
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Principal
from forgepilot.api.auth.tokens import (
    ACCESS_TOKEN_TTL_SECONDS,
    REFRESH_TOKEN_TTL_SECONDS,
    IssuedToken,
    issue_token,
)
from forgepilot.domain.authz.capabilities import PrincipalContext


class IdentityProvider(Protocol):
    """企业 IdP 的最小接口（真实实现对接企业 OIDC）。"""

    async def exchange_code(self, code: str) -> ExternalIdentity: ...


@dataclass(frozen=True)
class ExternalIdentity:
    """IdP 侧的身份信息。"""

    external_id: str
    name: str
    groups: tuple[str, ...]
    active: bool = True


@dataclass(frozen=True)
class SessionTokens:
    """SSO 回调的返回。"""

    principal_id: uuid.UUID
    access_token: IssuedToken
    refresh_token: IssuedToken


async def sync_principal(session: AsyncSession, identity: ExternalIdentity) -> Principal:
    """按 ``external_id`` 对齐账号镜像。"""
    existing = (
        await session.execute(
            select(
                Principal.id,
                Principal.external_id,
                Principal.name,
                Principal.groups,
                Principal.active,
            ).where(Principal.external_id == identity.external_id)
        )
    ).one_or_none()
    if existing is None:
        principal = Principal(
            id=uuid.uuid4(),
            external_id=identity.external_id,
            name=identity.name,
            groups=list(identity.groups),
            active=identity.active,
        )
        session.add(principal)
        await session.flush()
        return principal

    # 只读同步：更新姓名、权限组与在职状态
    await session.execute(
        update(Principal)
        .where(Principal.id == existing.id)
        .values(
            name=identity.name,
            groups=list(identity.groups),
            active=identity.active,
        )
    )
    return Principal(
        id=existing.id,
        external_id=existing.external_id,
        name=identity.name,
        groups=list(identity.groups),
        active=identity.active,
    )


async def complete_sso_callback(
    session: AsyncSession,
    provider: IdentityProvider,
    code: str,
) -> SessionTokens:
    """SSO 回调：换身份 → 对齐账号 → 签发令牌。"""
    identity = await provider.exchange_code(code)
    principal = await sync_principal(session, identity)
    return SessionTokens(
        principal_id=principal.id,
        access_token=issue_token(
            principal.id, token_type="access", ttl_seconds=ACCESS_TOKEN_TTL_SECONDS
        ),
        refresh_token=issue_token(
            principal.id, token_type="refresh", ttl_seconds=REFRESH_TOKEN_TTL_SECONDS
        ),
    )


async def load_principal_context(
    session: AsyncSession, principal_id: uuid.UUID
) -> PrincipalContext | None:
    """按令牌里的 subject 载入主体上下文（每次请求都读库 → 权限实时生效）。"""
    principal = (
        await session.execute(
            select(
                Principal.id,
                Principal.groups,
                Principal.active,
            ).where(Principal.id == principal_id)
        )
    ).one_or_none()
    if principal is None:
        return None
    return PrincipalContext(
        id=principal.id,
        groups=tuple(principal.groups or ()),
        active=principal.active,
    )


def session_payload(tokens: SessionTokens) -> dict[str, Any]:
    """SSO 回调的响应体（不含任何凭据明文，design §3.1.6）。"""
    return {
        "data": {
            "principal_id": str(tokens.principal_id),
            "access_token": tokens.access_token.token,
            "access_expires_at": tokens.access_token.expires_at,
            "refresh_token": tokens.refresh_token.token,
            "refresh_expires_at": tokens.refresh_token.expires_at,
            "token_type": "Bearer",
        }
    }
