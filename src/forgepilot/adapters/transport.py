"""外部系统的 HTTP 传输层。

适配器只依赖 ``HttpTransport`` 协议，测试可注入假实现，不必真起服务。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from forgepilot.adapters.errors import (
    BadDataError,
    PermissionDeniedError,
    StateConflictError,
    TransientError,
)


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    body: str
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> Any:
        import json

        try:
            return json.loads(self.body)
        except json.JSONDecodeError as exc:
            raise BadDataError(f"响应不是合法 JSON：{exc}") from exc


class HttpTransport(Protocol):
    """外部系统访问的统一出口。"""

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse: ...


class HttpxTransport:
    """基于 httpx 的真实实现。"""

    def __init__(self, client: Any, *, timeout: float = 30.0) -> None:
        self._client = client
        self._timeout = timeout

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        try:
            response = await self._client.request(
                method,
                url,
                params=params,
                json=json,
                headers=headers,
                timeout=self._timeout,
            )
        except Exception as exc:
            raise TransientError(f"HTTP 调用失败：{exc}") from exc
        return HttpResponse(
            status_code=response.status_code,
            body=response.text,
            headers=dict(response.headers),
        )


def raise_for_status(response: HttpResponse, adapter: str) -> None:
    """把 HTTP 状态码映射到适配器层的错误分类。"""
    if response.is_success:
        return
    if response.status_code in (401, 403):
        raise PermissionDeniedError(
            f"{adapter} 拒绝访问（HTTP {response.status_code}）", adapter=adapter
        )
    if response.status_code == 409:
        raise StateConflictError(f"{adapter} 状态冲突（HTTP 409）", adapter=adapter)
    if response.status_code == 429 or response.status_code >= 500:
        raise TransientError(
            f"{adapter} 暂时不可用（HTTP {response.status_code}）", adapter=adapter
        )
    raise TransientError(f"{adapter} 调用失败（HTTP {response.status_code}）", adapter=adapter)
