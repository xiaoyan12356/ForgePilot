"""全链路追踪 ID（design §7.1 / §3.4.1）。

``X-Request-Id`` 是客户端可传的请求标识；缺失时由服务端生成 uuid4 并在响应头回传。
同一个值同时充当 **trace_id**：v1 不做多 span 拆分，一次请求 = 一条 trace，
事件信封、任务行、产物元数据携带的都是它（design §3.4.1 / §7.1）。

用 ``ContextVar`` 承载，这样 ``await`` 链路上任何一层都能读到同一个值，
不需要把 trace_id 一层层往下传参。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token

REQUEST_ID_HEADER = "X-Request-Id"

_request_id: ContextVar[str | None] = ContextVar("forgepilot_request_id", default=None)


def new_request_id() -> str:
    """生成一个新的请求 ID（uuid4）。"""
    return str(uuid.uuid4())


def bind_request_id(request_id: str) -> Token[str | None]:
    """把请求 ID 绑定到当前上下文，返回可用于还原的 token。"""
    return _request_id.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    _request_id.reset(token)


@contextmanager
def request_scope(request_id: str | None = None) -> Iterator[str]:
    """把一段逻辑绑定到某个请求 ID。"""
    value = request_id or new_request_id()
    token = bind_request_id(value)
    try:
        yield value
    finally:
        reset_request_id(token)


def current_request_id() -> str | None:
    """当前上下文里的请求 ID（不在请求链路里时为 None）。"""
    return _request_id.get()


def current_trace_id() -> str | None:
    """当前上下文的 trace_id（v1 与 request_id 同值）。"""
    return _request_id.get()


def resolve_request_id(header_value: str | None) -> str:
    """从请求头解析请求 ID；缺失或非法则生成。"""
    if header_value:
        candidate = header_value.strip()
        if candidate:
            return candidate[:64]
    return new_request_id()
