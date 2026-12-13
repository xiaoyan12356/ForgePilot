"""主模型适配器。

X5 红线：只做适配与调用，不自研模型、不训练、不微调。

design §8.4：模型的熔断粒度是 **provider + model**，不是整个适配器 ——
一个模型挂了不应影响其他模型的可用性，因此这里按 (provider, model) 维度
各自持有熔断器。

结构化输出的 schema 校验由 Task 15 的 ``pl_ai`` 层负责；本层只负责把请求
发出去并把响应取回来。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar

from forgepilot.adapters.base import (
    AdapterPolicy,
    Health,
    RestAdapter,
    RestRequest,
    RestResponse,
)
from forgepilot.adapters.circuit import CircuitBreaker, CircuitConfig, CircuitState


@dataclass(frozen=True)
class ModelRequest(RestRequest):
    """一次模型调用。

    ``provider`` 与 ``model`` 决定用哪个熔断器（design §8.4）。
    """

    provider: str = ""
    model: str = ""


class ModelAdapter(RestAdapter):
    """OpenAI 兼容的主模型适配器。"""

    name: ClassVar[str] = "model"
    base_path: ClassVar[str] = "/v1"
    auth_header: ClassVar[str] = "Authorization"

    # design §8.2：初筛模型重试 3 次、熔断 5 次开；耗尽后转「待补充（系统原因）」
    policy: ClassVar[AdapterPolicy] = AdapterPolicy(
        max_retries=3,
        circuit=CircuitConfig(failure_threshold=5),
        # 模型调用没有副作用，重试天然幂等（design §8.3 的幂等前提自动满足）
        retry_requires_idempotency=False,
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._breakers: dict[tuple[str, str], CircuitBreaker] = {}

    def _headers(self, request: RestRequest) -> dict[str, str]:
        """OpenAI 兼容网关要 ``Authorization: Bearer <token>``。

        基类只把 token 原样放进头里（GitLab 风格的 ``PRIVATE-TOKEN``），
        而 OpenAI 系的网关要求带 ``Bearer `` 前缀。
        """
        headers = super()._headers(request)
        token = headers.get(self.auth_header)
        if token and not token.lower().startswith("bearer "):
            headers[self.auth_header] = f"Bearer {token}"
        return headers

    def breaker_for(self, provider: str, model: str) -> CircuitBreaker:
        """取 (provider, model) 维度上的熔断器（design §8.4 的粒度）。"""
        key = (provider, model)
        breaker = self._breakers.get(key)
        if breaker is None:
            breaker = CircuitBreaker(f"{self.name}:{provider}:{model}", self._policy.circuit)
            self._breakers[key] = breaker
        return breaker

    def _breaker_for(self, request: Any) -> CircuitBreaker:
        return self.breaker_for(getattr(request, "provider", ""), getattr(request, "model", ""))

    @property
    def health(self) -> Health:
        """聚合各 provider+model 的熔断状态。

        默认实现读的是单个熔断器，而模型适配器按维度分开了 —— 直接用默认实现
        会永远显示 closed，掩盖某个模型已经熔断的事实。
        """
        breakers = list(self._breakers.values())
        open_count = sum(1 for b in breakers if b.state == CircuitState.OPEN)
        if not breakers:
            return super().health
        overall = CircuitState.OPEN if open_count == len(breakers) else CircuitState.CLOSED
        return Health(
            name=self.name,
            healthy=open_count < len(breakers),
            circuit_state=str(overall),
            detail={
                "adapter": self.name,
                "breakers": len(breakers),
                "open_breakers": open_count,
            },
        )

    async def chat_completion(
        self,
        *,
        provider: str,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.0,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """发起一次对话补全。

        ``temperature`` 默认 0：初筛与验收类任务要可复现。
        """
        request = ModelRequest(
            method="POST",
            path="/chat/completions",
            body={
                "model": model,
                "messages": messages,
                "temperature": temperature,
            },
            idempotency_key=idempotency_key,
            provider=provider,
            model=model,
        )
        return await self.call(request)

    async def embed(
        self,
        *,
        provider: str,
        model: str,
        inputs: list[str],
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """向量化（代码检索召回用）。"""
        request = ModelRequest(
            method="POST",
            path="/embeddings",
            body={"model": model, "input": inputs},
            idempotency_key=idempotency_key,
            provider=provider,
            model=model,
        )
        return await self.call(request)
