"""适配器测试的公共夹具：假传输层、可控时钟、可控 sleep。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from forgepilot.adapters.transport import HttpResponse


@dataclass
class FakeTransport:
    """记录调用并返回固定响应的假传输层。"""

    status_code: int = 200
    body: str = "{}"
    error: Exception | None = None
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "params": params,
                "json": json,
                "headers": headers,
            }
        )
        if self.error is not None:
            raise self.error
        return HttpResponse(status_code=self.status_code, body=self.body)


class RecordingSleep:
    """记录退避时长的假 sleep。"""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


class FakeClock:
    """可手动推进的单调时钟。"""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def fake_transport() -> FakeTransport:
    return FakeTransport()


@pytest.fixture
def recording_sleep() -> RecordingSleep:
    return RecordingSleep()


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()
