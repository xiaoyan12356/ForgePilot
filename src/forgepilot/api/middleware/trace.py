"""请求 ID 中间件（design §3.1.2 / §7.1）。

- ``X-Request-Id`` 缺失 → 生成 uuid4
- 响应头回传 ``X-Request-Id``（无论客户端有没有传）
- 把请求 ID 绑定到上下文，供事件、任务行、产物元数据取用
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp

from forgepilot.common.trace import (
    REQUEST_ID_HEADER,
    bind_request_id,
    reset_request_id,
    resolve_request_id,
)


class RequestIdMiddleware(BaseHTTPMiddleware):
    """给每个请求绑定一个 request_id / trace_id。"""

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request_id = resolve_request_id(request.headers.get(REQUEST_ID_HEADER))
        token = bind_request_id(request_id)
        try:
            response = await call_next(request)
        finally:
            reset_request_id(token)
        response.headers[REQUEST_ID_HEADER] = request_id
        return response
