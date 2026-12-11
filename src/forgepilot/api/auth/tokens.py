"""令牌签发与校验（design §3.1.2 / §5.1）。

- access token：30 分钟有效
- refresh token：7 天有效

令牌是**无状态签名**的（HMAC-SHA256），**不含权限声明** —— 权限每次请求都到库里
重新判定（design §2.3.6「权在服务端」）。因此账号离职、权限组变更在**下一次请求**
就生效，不需要等令牌过期，也不需要撤销令牌。

> design §5.1 写的是「refresh token（7d，**存哈希**）」。存哈希是为了支持**撤销**，
> 而 design §4.2 的 15 张表里没有会话表 —— 撤销能力因此无处落地。v1 不需要它：
> 权限是每次请求实时判定的，登出与离职都立刻生效。该差异已记入 tasks-v1.md 的偏差表。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any

TOKEN_SECRET_ENV = "FORGEPILOT_TOKEN_SECRET"
ACCESS_TOKEN_TTL_SECONDS = 30 * 60
REFRESH_TOKEN_TTL_SECONDS = 7 * 24 * 60 * 60


class TokenError(Exception):
    """令牌无效或过期。"""


@dataclass(frozen=True)
class IssuedToken:
    token: str
    expires_at: int
    token_type: str


@dataclass(frozen=True)
class TokenClaims:
    subject: uuid.UUID
    issued_at: int
    expires_at: int
    token_type: str

    @property
    def is_expired(self) -> bool:
        return time.time() >= self.expires_at


def _secret() -> bytes:
    secret = os.environ.get(TOKEN_SECRET_ENV)
    if not secret:
        raise TokenError(f"未设置 {TOKEN_SECRET_ENV}，无法签发令牌（design §5.2：密钥不入库）")
    return secret.encode("utf-8")


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(raw: str) -> bytes:
    padding = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(raw + padding)


def _sign(payload: str) -> str:
    digest = hmac.new(_secret(), payload.encode("utf-8"), hashlib.sha256).digest()
    return _b64encode(digest)


def issue_token(
    subject: uuid.UUID, *, token_type: str = "access", ttl_seconds: int | None = None
) -> IssuedToken:
    """签发令牌。"""
    if ttl_seconds is None:
        ttl_seconds = (
            ACCESS_TOKEN_TTL_SECONDS if token_type == "access" else REFRESH_TOKEN_TTL_SECONDS
        )
    now = int(time.time())
    expires_at = now + ttl_seconds
    payload: dict[str, Any] = {
        "sub": str(subject),
        "iat": now,
        "exp": expires_at,
        "typ": token_type,
        "jti": uuid.uuid4().hex,
    }
    encoded = _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    return IssuedToken(
        token=f"{encoded}.{_sign(encoded)}",
        expires_at=expires_at,
        token_type=token_type,
    )


def verify_token(token: str, *, expected_type: str | None = None) -> TokenClaims:
    """校验令牌；无效或过期抛 ``TokenError``。"""
    encoded, _, signature = token.partition(".")
    if not encoded or not signature:
        raise TokenError("令牌格式非法")
    if not hmac.compare_digest(_sign(encoded), signature):
        raise TokenError("令牌签名不匹配")
    try:
        payload = json.loads(_b64decode(encoded))
    except (ValueError, json.JSONDecodeError) as exc:
        raise TokenError("令牌内容非法") from exc
    try:
        claims = TokenClaims(
            subject=uuid.UUID(payload["sub"]),
            issued_at=int(payload["iat"]),
            expires_at=int(payload["exp"]),
            token_type=str(payload["typ"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise TokenError("令牌内容非法") from exc
    if claims.is_expired:
        raise TokenError("令牌已过期")
    if expected_type is not None and claims.token_type != expected_type:
        raise TokenError(f"令牌类型不符，期望 {expected_type}")
    return claims


def extract_bearer(header_value: str | None) -> str | None:
    """从 ``Authorization: Bearer xxx`` 里取出令牌。"""
    if not header_value:
        return None
    scheme, _, token = header_value.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    return token


def claims_to_payload(claims: TokenClaims) -> dict[str, Any]:
    return {
        "sub": str(claims.subject),
        "typ": claims.token_type,
        "exp": claims.expires_at,
    }
