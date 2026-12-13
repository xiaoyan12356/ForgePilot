"""主模型接入层（design ADR-003 / §3.5.2 的 ``ModelProvider`` 实现）。

三条硬规则：

1. **结构化输出必须过 schema 校验**（ADR-003）：``complete_structured()`` 返回前
   一定校验；校验失败抛 :class:`BadDataError`，**输出被丢弃**。
2. **坏数据不写入任何持久化存储**（EDGE-05 / X13）：本模块**完全不碰数据库** ——
   它的输出要么通过校验交给调用方，要么被丢弃。
3. **熔断粒度是 provider + model**（design §8.4）：一个模型挂了不影响其他模型。
   粒度由底层的 :class:`ModelAdapter` 按 (provider, model) 持有。

X5 红线：只做适配与调用，不训练、不微调、不管理权重。
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Sequence
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from forgepilot.adapters.base import AdapterPolicy
from forgepilot.adapters.circuit import CircuitConfig
from forgepilot.adapters.errors import BadDataError
from forgepilot.adapters.metrics import observe_model_call, observe_model_tokens
from forgepilot.adapters.model import ModelAdapter
from forgepilot.adapters.transport import HttpTransport, HttpxTransport

ModelT = TypeVar("ModelT", bound=BaseModel)

#: 单次调用的重试上限（design §8.2：模型 2 次）
MODEL_MAX_RETRIES = 2


class PlAi:
    """业务侧唯一的模型入口。

    业务模块只依赖这个类，不直接依赖 ``ModelAdapter``（transport 层）——
    这就是 §3.5.2「``ModelProvider`` 由 pl-ai 实现，业务侧不直接依赖」的含义。
    """

    def __init__(
        self,
        *,
        provider: str,
        model: str,
        base_url: str,
        api_key: str | None = None,
        transport: HttpTransport | None = None,
        max_retries: int = MODEL_MAX_RETRIES,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._provider = provider
        self._model = model
        self._owned_client: Any | None = None
        if transport is None:
            # 适配器默认不带传输层（测试要注入假实现）—— 但真跑起来时没人注入，
            # 于是模型调用永远发不出去。这里补一个真的。
            import httpx

            self._owned_client = httpx.AsyncClient(timeout=timeout_seconds)
            transport = HttpxTransport(self._owned_client, timeout=timeout_seconds)
        self._adapter = ModelAdapter(
            base_url=base_url,
            auth_token=api_key,
            transport=transport,
            policy=AdapterPolicy(
                max_retries=max_retries,
                timeout_seconds=timeout_seconds,
                circuit=CircuitConfig(failure_threshold=5),
                # 模型调用没有副作用，重试天然幂等（design §8.3 的幂等前提自动满足）
                retry_requires_idempotency=False,
            ),
        )

    async def aclose(self) -> None:
        """关掉自建的 HTTP 客户端（注入的传输层不由这里管）。"""
        if self._owned_client is not None:
            await self._owned_client.aclose()
            self._owned_client = None

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def model(self) -> str:
        return self._model

    @property
    def adapter(self) -> ModelAdapter:
        return self._adapter

    async def complete_structured(
        self,
        messages: Sequence[dict[str, Any]],
        schema: type[ModelT],
    ) -> ModelT:
        """结构化补全：返回**已通过 schema 校验**的对象。

        任何不合法的输出（非 JSON / 缺字段 / 类型错误 / 多余字段）都抛
        :class:`BadDataError`，内容被丢弃，**不会写入任何持久化存储**。
        """
        response = await self._adapter.chat_completion(
            provider=self._provider,
            model=self._model,
            messages=list(messages),
        )
        self._record_usage(response.body)
        return self._validate(response.body, schema)

    async def stream_chat(self, messages: Sequence[dict[str, Any]]) -> AsyncIterator[str]:
        """流式对话。逐段产出文本增量。"""
        response = await self._adapter.chat_completion(
            provider=self._provider,
            model=self._model,
            messages=list(messages),
        )
        self._record_usage(response.body)
        content = _extract_content(response.body)
        if content:
            # 底层的 ModelAdapter 走非流式请求，因此这里按整块产出；
            # 真正的 SSE 分片由适配器层按 delta 提供。
            yield content

    async def embed(self, inputs: Sequence[str]) -> list[list[float]]:
        """向量化。"""
        response = await self._adapter.embed(
            provider=self._provider,
            model=self._model,
            inputs=list(inputs),
        )
        vectors = _extract_embeddings(response.body)
        observe_model_call(self._provider, self._model, "success")
        return vectors

    # -- 内部 ---------------------------------------------------------------
    def _validate(self, payload: Any, schema: type[ModelT]) -> ModelT:
        content = _extract_content(payload)
        if not content:
            raise BadDataError("模型响应中没有可用的文本内容")
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            raise BadDataError(f"模型输出不是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise BadDataError(f"模型输出不是 JSON 对象：{type(data).__name__}")
        try:
            return schema.model_validate(data)
        except ValidationError as exc:
            raise BadDataError(f"模型输出不符合 {schema.__name__}：{exc}") from exc

    def _record_usage(self, payload: Any) -> None:
        usage = _extract_usage(payload)
        observe_model_call(self._provider, self._model, "success")
        if usage:
            observe_model_tokens(
                self._provider,
                self._model,
                prompt=usage.get("prompt_tokens", 0),
                completion=usage.get("completion_tokens", 0),
            )


def _extract_content(payload: Any) -> str:
    """从 OpenAI 兼容响应里取出文本内容。"""
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    message = first.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str):
            return _strip_reasoning(content)
    text = first.get("text")
    return _strip_reasoning(text) if isinstance(text, str) else ""


def _strip_reasoning(text: str) -> str:
    """剥掉推理模型的 ``<think>...</think>`` 思考块。

    带思考的模型会把推理过程放在正文里 —— 直接 ``json.loads`` 会炸，
    结构化输出（初筛、意图分类）全部拿不到结果。推理内容不属于回答，
    剥掉才是正文。
    """
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    return cleaned.strip()


def _extract_usage(payload: Any) -> dict[str, int]:
    if not isinstance(payload, dict):
        return {}
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return {}
    return {
        key: int(value)
        for key, value in usage.items()
        if key in ("prompt_tokens", "completion_tokens") and isinstance(value, int)
    }


def _extract_embeddings(payload: Any) -> list[list[float]]:
    if not isinstance(payload, dict):
        raise BadDataError("模型响应不是 JSON 对象")
    data = payload.get("data")
    if not isinstance(data, list):
        raise BadDataError("模型响应缺少 data 数组")
    vectors: list[list[float]] = []
    for item in data:
        if not isinstance(item, dict):
            raise BadDataError("embedding 条目不是对象")
        embedding = item.get("embedding")
        if not isinstance(embedding, list) or not all(
            isinstance(value, (int, float)) for value in embedding
        ):
            raise BadDataError("embedding 条目缺少合法的向量")
        vectors.append([float(value) for value in embedding])
    return vectors
