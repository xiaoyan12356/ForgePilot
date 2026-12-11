"""Task 5 验收：幂等键登记、指纹校验、并发与回放。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from forgepilot.adapters.db.models import IdempotencyKey
from forgepilot.adapters.db.session import create_session_factory
from forgepilot.api.middleware.idempotency import IDEMPOTENCY_HEADER, IdempotencyMiddleware
from forgepilot.domain.common.idempotency import (
    RETENTION_DAYS,
    IdempotencyOutcome,
    IdempotencyStore,
    compute_request_hash,
)

ENDPOINT = "POST /tickets"


def build_app(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    side_effects: list[int] | None = None,
) -> FastAPI:
    app = FastAPI()
    app.add_middleware(IdempotencyMiddleware, session_factory=session_factory, wait_seconds=3.0)

    @app.post("/tickets")
    async def create_ticket(request: Request) -> JSONResponse:
        payload = await request.json()
        if side_effects is not None:
            side_effects.append(1)
        return JSONResponse(
            status_code=201,
            content={"data": {"ticket_id": str(uuid.uuid4()), "echo": payload}},
        )

    return app


@pytest.fixture
async def session_factory(
    migrated_database: str,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(migrated_database)
    try:
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 验收标准 1：同一 (key, endpoint) 重复提交返回与首次逐字节相同的响应体
# ---------------------------------------------------------------------------
async def test_repeat_returns_identical_body(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    side_effects: list[int] = []
    app = build_app(session_factory, side_effects=side_effects)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {IDEMPOTENCY_HEADER: "key-1"}
        first = await client.post("/tickets", json={"title": "A"}, headers=headers)
        second = await client.post("/tickets", json={"title": "A"}, headers=headers)

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.content == second.content, "重复提交必须逐字节返回首次响应"
    assert len(side_effects) == 1, "重复提交不得重复产生副作用"


# ---------------------------------------------------------------------------
# 验收标准 2：同一 key 配不同请求体 → 409
# ---------------------------------------------------------------------------
async def test_same_key_different_body_conflicts(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    app = build_app(session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {IDEMPOTENCY_HEADER: "key-2"}
        first = await client.post("/tickets", json={"title": "A"}, headers=headers)
        conflict = await client.post("/tickets", json={"title": "B"}, headers=headers)

    assert first.status_code == 201
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"


# ---------------------------------------------------------------------------
# 验收标准 3：并发提交同一 key 的 10 个请求，只有 1 个产生副作用
# ---------------------------------------------------------------------------
async def test_concurrent_same_key_has_single_side_effect(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    side_effects: list[int] = []
    app = build_app(session_factory, side_effects=side_effects)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        headers = {IDEMPOTENCY_HEADER: "key-3"}
        responses = await asyncio.gather(
            *(client.post("/tickets", json={"title": "A"}, headers=headers) for _ in range(10))
        )

    assert len(side_effects) == 1, f"只应有 1 次副作用，实际 {len(side_effects)}"
    bodies = {r.content for r in responses}
    assert len(bodies) == 1, "并发的重复请求必须返回同一个结果"


# ---------------------------------------------------------------------------
# 验收标准 4：幂等记录同时保存请求指纹、首次资源 ID 与响应快照三列
# ---------------------------------------------------------------------------
async def test_record_stores_fingerprint_resource_and_snapshot(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    app = build_app(session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/tickets", json={"title": "A"}, headers={IDEMPOTENCY_HEADER: "key-4"}
        )

    async with session_factory() as session:
        row = (
            await session.execute(
                select(
                    IdempotencyKey.request_hash,
                    IdempotencyKey.response_snapshot,
                    IdempotencyKey.resource_id,
                ).where(IdempotencyKey.key == "key-4")
            )
        ).one()

    assert row.request_hash == compute_request_hash({"title": "A"})
    assert row.response_snapshot is not None
    assert row.response_snapshot["status_code"] == response.status_code
    assert str(row.resource_id) == response.json()["data"]["ticket_id"]


# ---------------------------------------------------------------------------
# 验收标准 5：POST 写接口缺少幂等键 → 400
# ---------------------------------------------------------------------------
async def test_post_without_idempotency_key_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    side_effects: list[int] = []
    app = build_app(session_factory, side_effects=side_effects)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/tickets", json={"title": "A"})

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_PARAM"
    assert side_effects == []


# ---------------------------------------------------------------------------
# 验收标准 6：幂等记录保留 7 天后清理
# ---------------------------------------------------------------------------
async def test_expired_records_are_purged(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        session.add(
            IdempotencyKey(
                key="old-key",
                endpoint=ENDPOINT,
                request_hash="h",
                created_at=datetime.now(UTC) - timedelta(days=30),
            )
        )
        await session.commit()

    async with session_factory() as session:
        store = IdempotencyStore(session)
        purged = await store.purge_expired()
        await session.commit()
        remaining = (
            await session.execute(
                select(func.count())
                .select_from(IdempotencyKey)
                .where(IdempotencyKey.key == "old-key")
            )
        ).scalar_one()

    assert purged == 1
    assert remaining == 0
    assert RETENTION_DAYS == 7


# ---------------------------------------------------------------------------
# 领域层行为
# ---------------------------------------------------------------------------
async def test_store_outcomes(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        store = IdempotencyStore(session)
        first = await store.acquire(key="k", endpoint=ENDPOINT, request_hash="h1")
        assert first.outcome is IdempotencyOutcome.ACQUIRED

        await store.complete(
            first,
            resource_id=uuid.uuid4(),
            response_snapshot={"status_code": 200},
        )
        await session.commit()

    async with session_factory() as session:
        store = IdempotencyStore(session)
        replay = await store.acquire(key="k", endpoint=ENDPOINT, request_hash="h1")
        assert replay.outcome is IdempotencyOutcome.REPLAYED
        assert replay.response_snapshot == {"status_code": 200}

        conflict = await store.acquire(key="k", endpoint=ENDPOINT, request_hash="h2")
        assert conflict.outcome is IdempotencyOutcome.CONFLICT

        await store.release(replay)
        await session.commit()

    async with session_factory() as session:
        store = IdempotencyStore(session)
        again = await store.acquire(key="k", endpoint=ENDPOINT, request_hash="h1")
        assert again.outcome is IdempotencyOutcome.ACQUIRED


def test_request_hash_is_key_order_insensitive() -> None:
    assert compute_request_hash({"a": 1, "b": 2}) == compute_request_hash({"b": 2, "a": 1})
    assert compute_request_hash({"a": 1}) != compute_request_hash({"a": 2})


def test_request_hash_accepts_bytes_and_objects() -> None:
    assert compute_request_hash(b'{"a":1}') == compute_request_hash({"a": 1})


def _unused(*args: Any) -> None:  # pragma: no cover
    return None
