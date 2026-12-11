"""令牌签发/校验与 SSO 账号映射测试（Task 6 的一部分）。"""

from __future__ import annotations

import time
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Principal
from forgepilot.api.auth.sso import ExternalIdentity, sync_principal
from forgepilot.api.auth.tokens import (
    ACCESS_TOKEN_TTL_SECONDS,
    REFRESH_TOKEN_TTL_SECONDS,
    TOKEN_SECRET_ENV,
    TokenError,
    extract_bearer,
    issue_token,
    verify_token,
)


@pytest.fixture(autouse=True)
def _token_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TOKEN_SECRET_ENV, "test-secret-not-a-real-key")


def test_access_and_refresh_ttl() -> None:
    assert ACCESS_TOKEN_TTL_SECONDS == 30 * 60
    assert REFRESH_TOKEN_TTL_SECONDS == 7 * 24 * 60 * 60


def test_issue_and_verify_roundtrip() -> None:
    subject = uuid.uuid4()
    issued = issue_token(subject)
    claims = verify_token(issued.token, expected_type="access")
    assert claims.subject == subject
    assert claims.token_type == "access"
    assert issued.expires_at > time.time()


def test_expired_token_is_rejected() -> None:
    issued = issue_token(uuid.uuid4(), ttl_seconds=-1)
    with pytest.raises(TokenError, match="过期"):
        verify_token(issued.token)


def test_tampered_signature_is_rejected() -> None:
    issued = issue_token(uuid.uuid4())
    tampered = issued.token[:-1] + ("a" if issued.token[-1] != "a" else "b")
    with pytest.raises(TokenError, match="签名"):
        verify_token(tampered)


def test_wrong_token_type_is_rejected() -> None:
    issued = issue_token(uuid.uuid4(), token_type="refresh")
    with pytest.raises(TokenError, match="令牌类型"):
        verify_token(issued.token, expected_type="access")


def test_malformed_token_is_rejected() -> None:
    with pytest.raises(TokenError):
        verify_token("not-a-token")


def test_missing_secret_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(TOKEN_SECRET_ENV, raising=False)
    with pytest.raises(TokenError, match="FORGEPILOT_TOKEN_SECRET"):
        issue_token(uuid.uuid4())


def test_extract_bearer() -> None:
    assert extract_bearer("Bearer abc") == "abc"
    assert extract_bearer("bearer abc") == "abc"
    assert extract_bearer("Basic abc") is None
    assert extract_bearer(None) is None
    assert extract_bearer("Bearer ") is None


# ---------------------------------------------------------------------------
# SSO 账号映射：principals 只是只读镜像
# ---------------------------------------------------------------------------
async def test_sync_principal_creates_mirror(db_session: AsyncSession) -> None:
    identity = ExternalIdentity(external_id="emp-1001", name="林子", groups=("forgepilot.repair",))
    principal = await sync_principal(db_session, identity)

    assert principal.external_id == "emp-1001"
    assert principal.name == "林子"
    assert principal.groups == ["forgepilot.repair"]
    assert principal.active is True


async def test_sync_principal_updates_existing_mirror(db_session: AsyncSession) -> None:
    first = await sync_principal(
        db_session,
        ExternalIdentity(external_id="emp-1002", name="旧名", groups=()),
    )
    second = await sync_principal(
        db_session,
        ExternalIdentity(external_id="emp-1002", name="新名", groups=("forgepilot.repair",)),
    )
    assert first.id == second.id, "同一外部账号必须映射到同一条镜像记录"

    row = (
        await db_session.execute(
            select(Principal.name, Principal.groups).where(Principal.id == first.id)
        )
    ).one()
    assert row.name == "新名"
    assert row.groups == ["forgepilot.repair"]


async def test_sync_principal_marks_departure(db_session: AsyncSession) -> None:
    await sync_principal(
        db_session, ExternalIdentity(external_id="emp-1003", name="离职", groups=())
    )
    principal = await sync_principal(
        db_session,
        ExternalIdentity(external_id="emp-1003", name="离职", groups=(), active=False),
    )
    assert principal.active is False
