"""适配器协议与基类。

design §3.5.1：

.. code-block:: python

    class Adapter(Protocol):
        name: str

        async def call(self, req: Request) -> Response: ...
        # 基类统一提供：timeout / retry / circuit_breaker / fault_injection / metrics

        @property
        def health(self) -> Health: ...

基类把「超时 → 故障注入 → 重试 → 熔断 → 指标」这条固定链路收敛到一处，
六个外部依赖（TAPD / Git / CI / 模型 / VM / 本地设备）只提供自己的业务调用。
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar, Generic, Protocol, TypeVar

from forgepilot.adapters.circuit import CircuitBreaker, CircuitConfig, CircuitState
from forgepilot.adapters.errors import (
    AdapterError,
    DependencyUnavailableError,
    TransientError,
)
from forgepilot.adapters.fault import FaultInjector
from forgepilot.adapters.metrics import observe_request, observe_retry, set_circuit_state
from forgepilot.adapters.transport import HttpTransport, raise_for_status

ReqT = TypeVar("ReqT")
ResT = TypeVar("ResT")

logger = logging.getLogger("forgepilot.adapters")

#: 一次调用最多重试的次数；配合指数退避 1s → 2s → 4s
DEFAULT_MAX_RETRIES = 3


@dataclass(frozen=True)
class AdapterPolicy:
    """单个适配器的重试 / 超时 / 熔断策略。

    默认值取自 design §8.2 错误处理矩阵：适配器层重试 3 次、熔断 5 次开。
    """

    max_retries: int = DEFAULT_MAX_RETRIES
    timeout_seconds: float = 30.0
    base_backoff_seconds: float = 1.0
    backoff_factor: float = 2.0
    max_backoff_seconds: float = 4.0
    jitter_ratio: float = 0.2
    #: 为 None 表示该依赖不熔断（VM / 本地设备 / KMS 走「不可用即降级」而非熔断）
    circuit: CircuitConfig | None = field(default_factory=CircuitConfig)
    #: 重试的前提是幂等：无幂等键的请求失败后直接抛出，不自动重试（design §8.3）
    retry_requires_idempotency: bool = True


@dataclass(frozen=True)
class Health:
    """适配器健康状态。"""

    name: str
    healthy: bool
    circuit_state: str
    detail: Mapping[str, Any] = field(default_factory=dict)


class Adapter(Protocol):
    """所有外部依赖适配器的统一协议。"""

    name: str

    async def call(self, req: Any) -> Any: ...

    @property
    def health(self) -> Health: ...


class BaseAdapter(Generic[ReqT, ResT]):
    """适配器基类：统一提供超时、重试、熔断、故障注入与指标。"""

    name: ClassVar[str] = ""
    policy: ClassVar[AdapterPolicy] = AdapterPolicy()

    def __init__(
        self,
        *,
        policy: AdapterPolicy | None = None,
        breaker: CircuitBreaker | None = None,
        injector: FaultInjector | None = None,
        transport: HttpTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._policy = policy or type(self).policy
        self._breaker = breaker or CircuitBreaker(self.name, self._policy.circuit, clock=clock)
        self._injector = injector or FaultInjector()
        self._transport = transport
        self._sleep = sleep or asyncio.sleep
        self._clock = clock
        self._attempts = 0

    # -- 对外 ----------------------------------------------------------------
    async def call(self, request: ReqT) -> ResT:
        """执行一次调用：熔断闸门 → 故障注入 → 超时包裹 → 重试。"""
        attempts = 0
        while True:
            breaker = self._breaker_for(request)
            self._attempts = attempts + 1
            if not breaker.allow_request():
                raise DependencyUnavailableError(f"{self.name} 熔断中，快速失败", adapter=self.name)

            started = self._clock()
            try:
                async with asyncio.timeout(self._policy.timeout_seconds):
                    await self._injector.maybe_fail(self.name, self._policy.timeout_seconds)
                    result = await self._do_call(request)
            except TimeoutError as exc:
                error: AdapterError = TransientError(
                    f"{self.name} 调用超时（{self._policy.timeout_seconds}s）",
                    adapter=self.name,
                )
                error.__cause__ = exc
            except AdapterError as exc:
                error = exc
            except Exception as exc:
                error = TransientError(f"{self.name} 调用失败：{exc}", adapter=self.name)
                error.__cause__ = exc
            else:
                breaker.record_success()
                self._record_state(breaker)
                duration = self._clock() - started
                observe_request(self.name, "success", duration)
                self._log_call("success", duration)
                return result

            breaker.record_failure()
            self._record_state(breaker)
            duration = self._clock() - started
            observe_request(self.name, error.error_code, duration)
            self._log_call(error.error_code, duration, error=error)

            if not error.retryable or attempts >= self._policy.max_retries:
                raise error
            if self._policy.retry_requires_idempotency and not self._is_idempotent(request):
                # 无幂等保证的请求不自动重试，避免重复副作用（design §8.3）
                raise error

            observe_retry(self.name)
            await self._sleep(self.backoff_delay(attempts))
            attempts += 1

    @property
    def health(self) -> Health:
        state = self._breaker.state
        return Health(
            name=self.name,
            healthy=state is not CircuitState.OPEN,
            circuit_state=str(state),
            detail={"adapter": self.name},
        )

    @property
    def breaker(self) -> CircuitBreaker:
        return self._breaker

    @property
    def last_attempt_count(self) -> int:
        """最近一次 ``call`` 的尝试次数（含首次），供测试断言重试上限。"""
        return self._attempts

    def backoff_delay(self, attempt: int) -> float:
        """指数退避 1s → 2s → 4s，带 ±20% 抖动（design §8.3）。"""
        base = self._policy.base_backoff_seconds * (self._policy.backoff_factor**attempt)
        capped = min(base, self._policy.max_backoff_seconds)
        spread = self._policy.jitter_ratio
        # 抖动只需「打散重试同步」，不需要密码学强度
        return capped * random.uniform(1 - spread, 1 + spread)  # noqa: S311

    # -- 子类实现 ------------------------------------------------------------
    async def _do_call(self, request: ReqT) -> ResT:
        raise NotImplementedError

    # -- 内部 ----------------------------------------------------------------
    def _is_idempotent(self, request: ReqT) -> bool:
        return bool(getattr(request, "idempotency_key", None))

    def _breaker_for(self, request: ReqT) -> CircuitBreaker:
        """取本次调用适用的熔断器。

        默认一个适配器一个熔断器；模型适配器按 provider + model 维度分（design §8.4）。
        """
        return self._breaker

    def _record_state(self, breaker: CircuitBreaker) -> None:
        set_circuit_state(self.name, str(breaker.state))

    def _log_call(self, outcome: str, duration: float, error: AdapterError | None = None) -> None:
        """记录一次调用结果。

        **只记标识与结果，不记请求/响应正文** —— 请求体里可能带凭据
        （design §5.2 日志脱敏）。需要落正文时必须先过 ``common.redact``。
        """
        logger.info(
            "adapter_call",
            extra={
                "adapter": self.name,
                "event": "adapter_call",
                "outcome": outcome,
                "duration_seconds": round(duration, 6),
                "circuit_state": str(self._breaker.state),
                "error_code": error.error_code if error else None,
            },
        )


# ---------------------------------------------------------------------------
# REST 形态的适配器
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RestRequest:
    """一次 REST 调用。

    端点路径由调用方给出，适配器只负责补 base_url 与鉴权头 —— 这样换供应商
    （proposal A1：Git 平台未定）只是改配置，不是改代码。
    """

    method: str
    path: str
    query: Mapping[str, str] = field(default_factory=dict)
    body: Mapping[str, Any] | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    idempotency_key: str | None = None


@dataclass(frozen=True)
class RestResponse:
    status_code: int
    body: Any
    headers: Mapping[str, str] = field(default_factory=dict)


class RestAdapter(BaseAdapter[RestRequest, RestResponse]):
    """基于 HTTP 的适配器基类。"""

    #: 供应商 API 的路径前缀，可在子类或配置里覆盖
    base_path: ClassVar[str] = ""
    #: 鉴权头名与取值来源由子类提供
    auth_header: ClassVar[str] = "Authorization"

    def __init__(
        self,
        *,
        base_url: str,
        auth_token: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._base_url = base_url.rstrip("/")
        self._auth_token = auth_token

    def _url(self, path: str) -> str:
        prefix = self.base_path.rstrip("/")
        suffix = path if path.startswith("/") else f"/{path}"
        return f"{self._base_url}{prefix}{suffix}"

    def _headers(self, request: RestRequest) -> dict[str, str]:
        headers = dict(request.headers)
        if self._auth_token:
            headers[self.auth_header] = self._auth_token
        if request.idempotency_key:
            headers["Idempotency-Key"] = request.idempotency_key
        return headers

    async def _do_call(self, request: RestRequest) -> RestResponse:
        if self._transport is None:
            raise TransientError(f"{self.name} 未配置传输层", adapter=self.name)
        response = await self._transport.request(
            request.method,
            self._url(request.path),
            params=dict(request.query) or None,
            json=dict(request.body) if request.body is not None else None,
            headers=self._headers(request),
        )
        raise_for_status(response, self.name)
        try:
            payload = response.json()
        except Exception:
            payload = response.body
        return RestResponse(
            status_code=response.status_code,
            body=payload,
            headers=response.headers,
        )
