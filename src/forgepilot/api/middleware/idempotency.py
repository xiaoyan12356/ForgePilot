"""幂等中间件（design ADR-012 / §3.1.4）。

对 ``POST`` 写接口：

1. 缺 ``Idempotency-Key`` → 400 ``INVALID_PARAM``（INV-6：所有写接口必须带幂等键）
2. 同 key 同请求体且已有结果 → **原样回放**首次响应
3. 同 key 不同请求体 → 409 ``IDEMPOTENCY_KEY_CONFLICT``
4. 抢到键 → 执行接口，把响应体存成快照；下次同 key 直接回放

服务端错误（5xx）会**撤销登记**，让客户端重试能真正重跑 —— 否则一次偶发失败就把
这个键永久标记成「已完成」，后续重试全都拿到那个错误。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp

from forgepilot.domain.common.idempotency import (
    IdempotencyOutcome,
    IdempotencyStore,
    Reservation,
    compute_request_hash,
)

IDEMPOTENCY_HEADER = "Idempotency-Key"


def _error(code: str, message: str, status: int, **details: Any) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"code": code, "message": message, "details": details}},
    )


class IdempotencyMiddleware(BaseHTTPMiddleware):
    """给写接口加幂等保护。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        wait_seconds: float = 5.0,
        excluded_paths: tuple[str, ...] = (),
    ) -> None:
        super().__init__(app)
        self._session_factory = session_factory
        self._wait_seconds = wait_seconds
        self._excluded_paths = excluded_paths

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method != "POST" or request.url.path in self._excluded_paths:
            return await call_next(request)

        body = await request.body()
        key = request.headers.get(IDEMPOTENCY_HEADER)
        if not key:
            return _error(
                "INVALID_PARAM",
                f"写接口必须携带 {IDEMPOTENCY_HEADER} 头",
                400,
            )

        endpoint = f"{request.method} {request.url.path}"
        request_hash = compute_request_hash(body)

        async with self._session_factory() as session:
            store = IdempotencyStore(session)
            reservation = await store.acquire(
                key=key,
                endpoint=endpoint,
                request_hash=request_hash,
                wait_seconds=self._wait_seconds,
            )
            await session.commit()

        if reservation.outcome is IdempotencyOutcome.CONFLICT:
            return _error(
                "IDEMPOTENCY_KEY_CONFLICT",
                "同一幂等键被用于不同的请求体",
                409,
                key=key,
            )
        if reservation.outcome is IdempotencyOutcome.IN_PROGRESS:
            return _error(
                "IDEMPOTENCY_KEY_CONFLICT",
                "同一请求正在处理中，请稍后重试",
                409,
                key=key,
            )
        if reservation.outcome is IdempotencyOutcome.REPLAYED:
            return _replay(reservation)

        response = await call_next(request)
        payload = await _read_body(response)

        if response.status_code >= 500:
            # 服务端错误：撤销登记，让重试能真正重跑
            async with self._session_factory() as session:
                await IdempotencyStore(session).release(reservation)
                await session.commit()
            return _rebuild(response, payload)

        snapshot = _snapshot(response, payload)
        async with self._session_factory() as session:
            await IdempotencyStore(session).complete(
                reservation,
                resource_id=_resource_id(snapshot),
                response_snapshot=snapshot,
            )
            await session.commit()
        return _rebuild(response, payload)


def _replay(reservation: Reservation) -> Response:
    """原样回放首次响应。

    快照里存的是**原始字节**而不是解析后的 JSON 对象 —— PostgreSQL 的 JSONB
    会重排对象键，存解析结果会导致回放时字节序变化，「逐字节相同」就不成立。
    """
    snapshot = reservation.response_snapshot or {}
    raw = snapshot.get("body_text") or ""
    headers = {"Idempotency-Replayed": "true"}
    content_type = snapshot.get("content_type")
    if content_type:
        headers["content-type"] = content_type
    return Response(
        content=raw.encode("utf-8"),
        status_code=int(snapshot.get("status_code", 200)),
        headers=headers,
    )


def _snapshot(response: Response, payload: bytes) -> dict[str, Any]:
    return {
        "status_code": response.status_code,
        "body_text": payload.decode("utf-8", errors="replace"),
        "content_type": response.headers.get("content-type"),
    }


def _resource_id(snapshot: dict[str, Any]) -> uuid.UUID | None:
    """从响应体里取首次产生的资源 ID（存进幂等记录，便于回查）。"""
    raw = snapshot.get("body_text")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(body, dict):
        return None
    data = body.get("data")
    if not isinstance(data, dict):
        return None
    ticket_id = data.get("ticket_id")
    if not isinstance(ticket_id, str):
        return None
    try:
        return uuid.UUID(ticket_id)
    except ValueError:
        return None


async def _read_body(response: Response) -> bytes:
    """读出响应体并把流替换成可重放的内容。"""
    body_iterator = getattr(response, "body_iterator", None)
    if body_iterator is None:
        return getattr(response, "body", b"") or b""
    chunks: list[bytes] = []
    async for chunk in body_iterator:
        chunks.append(chunk if isinstance(chunk, bytes) else chunk.encode("utf-8"))
    payload = b"".join(chunks)
    response.body_iterator = _replayable(payload)  # type: ignore[attr-defined]
    return payload


async def _replayable(payload: bytes) -> Any:
    yield payload


def _rebuild(response: Response, payload: bytes) -> Response:
    """用已读出的响应体重建响应，保证内容不被消费掉。"""
    headers = dict(response.headers)
    headers.pop("content-length", None)
    media_type = response.headers.get("content-type")
    return Response(
        content=payload,
        status_code=response.status_code,
        headers=headers,
        media_type=media_type,
    )
