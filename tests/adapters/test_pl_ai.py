"""Task 16 验收：pl-ai 模型接入层与结构化输出校验。"""

from __future__ import annotations

import json as json_lib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from forgepilot.adapters.errors import AdapterError, BadDataError
from forgepilot.adapters.pl_ai import MODEL_MAX_RETRIES, PlAi
from forgepilot.adapters.schemas import StrictModel, SummaryExtraction, TriageExtraction
from forgepilot.adapters.transport import HttpResponse

SRC = Path(__file__).resolve().parents[2] / "src"


class StubTransport:
    """按队列返回预置响应。"""

    def __init__(self, *responses: dict[str, Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        self.calls.append({"method": method, "url": url, "json": json})
        payload = self._responses.pop(0) if self._responses else {}
        return HttpResponse(status_code=200, body=json_lib.dumps(payload, ensure_ascii=False))


def ok_response(content: str, **usage: int) -> dict[str, Any]:
    return {
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {
            "prompt_tokens": usage.get("prompt", 10),
            "completion_tokens": usage.get("completion", 5),
        },
    }


def make_ai(transport: StubTransport, **kwargs: Any) -> PlAi:
    return PlAi(
        provider=kwargs.pop("provider", "acme"),
        model=kwargs.pop("model", "gpt-x"),
        base_url="http://model.test",
        transport=transport,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 验收标准 1/2：三个能力；结构化输出必须过 schema
# ---------------------------------------------------------------------------
async def test_complete_structured_returns_validated_object() -> None:
    transport = StubTransport(
        ok_response(
            '{"repairable": true, "affected_version": "2.1.0", '
            '"reproduce_condition": "重试三次", "expected_behavior": "成功", '
            '"target_branch": "main"}'
        )
    )
    ai = make_ai(transport)
    result = await ai.complete_structured([{"role": "user", "content": "分析"}], TriageExtraction)

    assert isinstance(result, TriageExtraction)
    assert result.repairable is True
    assert result.affected_version == "2.1.0"


async def test_stream_chat_yields_content() -> None:
    transport = StubTransport(ok_response("流式内容"))
    ai = make_ai(transport)
    chunks = [chunk async for chunk in ai.stream_chat([{"role": "user", "content": "hi"}])]
    assert chunks == ["流式内容"]


async def test_embed_returns_vectors() -> None:
    transport = StubTransport({"data": [{"embedding": [0.1, 0.2]}]})
    ai = make_ai(transport)
    vectors = await ai.embed(["文本"])
    assert vectors == [[0.1, 0.2]]


# ---------------------------------------------------------------------------
# 验收标准 3：坏数据（缺字段 / 类型错误 / 非 JSON）被丢弃
# ---------------------------------------------------------------------------
async def test_non_json_output_is_bad_data() -> None:
    transport = StubTransport(ok_response("这不是 JSON"))
    ai = make_ai(transport)
    with pytest.raises(BadDataError, match="不是合法 JSON"):
        await ai.complete_structured([{"role": "user", "content": "x"}], TriageExtraction)


async def test_missing_field_is_bad_data() -> None:
    # repairable 是必填字段；四要素允许为 None（信息不足由就绪判定决定）
    transport = StubTransport(ok_response('{"affected_version": "2.1.0"}'))
    ai = make_ai(transport)
    with pytest.raises(BadDataError, match="不符合"):
        await ai.complete_structured([{"role": "user", "content": "x"}], TriageExtraction)


async def test_wrong_type_is_bad_data() -> None:
    # pydantic v2 的宽松模式会把 "yes"/"no" 转成布尔，必须用真正非法的值
    transport = StubTransport(ok_response('{"repairable": "maybe"}'))
    ai = make_ai(transport)
    with pytest.raises(BadDataError):
        await ai.complete_structured([{"role": "user", "content": "x"}], TriageExtraction)


async def test_extra_field_is_bad_data() -> None:
    """模型多吐字段一律视为坏数据（StrictModel 的 extra=forbid）。"""
    transport = StubTransport(ok_response('{"repairable": true, "assignee": "张三"}'))
    ai = make_ai(transport)
    with pytest.raises(BadDataError):
        await ai.complete_structured([{"role": "user", "content": "x"}], TriageExtraction)


async def test_non_json_object_is_bad_data() -> None:
    transport = StubTransport(ok_response("[1, 2, 3]"))
    ai = make_ai(transport)
    with pytest.raises(BadDataError):
        await ai.complete_structured([{"role": "user", "content": "x"}], TriageExtraction)


async def test_empty_content_is_bad_data() -> None:
    transport = StubTransport({"choices": []})
    ai = make_ai(transport)
    with pytest.raises(BadDataError, match="没有可用的文本"):
        await ai.complete_structured([{"role": "user", "content": "x"}], TriageExtraction)


# ---------------------------------------------------------------------------
# 验收标准 3（续）：坏数据不写入任何持久化存储
# ---------------------------------------------------------------------------
def test_pl_ai_does_not_touch_persistence() -> None:
    """pl-ai 完全不碰数据库 —— 结构上保证「坏数据不入库」。"""
    text = (SRC / "forgepilot" / "adapters" / "pl_ai.py").read_text(encoding="utf-8")
    for marker in ("adapters.db", "sqlalchemy", "insert(", "session"):
        assert marker not in text, f"pl_ai 不应出现 {marker}"


# ---------------------------------------------------------------------------
# 验收标准 4：熔断粒度为 provider + model
# ---------------------------------------------------------------------------
async def test_circuit_is_per_provider_and_model() -> None:
    from forgepilot.adapters.circuit import CircuitState

    class FailingTransport:
        async def request(self, *args: Any, **kwargs: Any) -> HttpResponse:
            raise ConnectionError("连不上")

    ai_a = PlAi(
        provider="acme",
        model="gpt-x",
        base_url="http://model.test",
        transport=FailingTransport(),
    )
    ai_b = PlAi(
        provider="other",
        model="gpt-y",
        base_url="http://model.test",
        transport=FailingTransport(),
    )
    for _ in range(6):
        with pytest.raises(AdapterError, match=r"调用失败|不可用|熔断"):
            await ai_a.complete_structured([{"role": "user", "content": "x"}], TriageExtraction)

    breaker_a = ai_a.adapter.breaker_for("acme", "gpt-x")
    breaker_b = ai_b.adapter.breaker_for("other", "gpt-y")
    assert breaker_a is not breaker_b, "不同 provider+model 必须用不同熔断器"
    assert breaker_a.state == CircuitState.OPEN
    assert breaker_b.state == CircuitState.CLOSED


# ---------------------------------------------------------------------------
# 验收标准 5：记录 token 用量与调用时延指标
# ---------------------------------------------------------------------------
async def test_token_usage_is_recorded() -> None:
    from prometheus_client import REGISTRY

    transport = StubTransport(
        ok_response(
            '{"summary": "修好了", "confidence": "high", "reasons": ["有测试"]}',
            prompt=30,
            completion=7,
        )
    )
    ai = make_ai(transport)
    await ai.complete_structured([{"role": "user", "content": "x"}], SummaryExtraction)

    prompt = REGISTRY.get_sample_value(
        "forgepilot_model_tokens_total",
        {"provider": "acme", "model": "gpt-x", "direction": "prompt"},
    )
    completion = REGISTRY.get_sample_value(
        "forgepilot_model_tokens_total",
        {"provider": "acme", "model": "gpt-x", "direction": "completion"},
    )
    calls = REGISTRY.get_sample_value(
        "forgepilot_model_calls_total",
        {"provider": "acme", "model": "gpt-x", "outcome": "success"},
    )
    assert prompt is not None
    assert prompt >= 30
    assert completion is not None
    assert completion >= 7
    assert calls is not None
    assert calls >= 1


# ---------------------------------------------------------------------------
# 验收标准 6：单次调用重试上限 2 次
# ---------------------------------------------------------------------------
async def test_retry_limit_is_two() -> None:
    assert MODEL_MAX_RETRIES == 2

    class FailingTransport:
        def __init__(self) -> None:
            self.calls = 0

        async def request(self, *args: Any, **kwargs: Any) -> HttpResponse:
            self.calls += 1
            raise ConnectionError("连不上")

    transport = FailingTransport()
    ai = PlAi(
        provider="acme",
        model="gpt-x",
        base_url="http://model.test",
        transport=transport,
    )
    with pytest.raises(AdapterError, match=r"调用失败|不可用|熔断"):
        await ai.complete_structured([{"role": "user", "content": "x"}], TriageExtraction)
    assert transport.calls == MODEL_MAX_RETRIES + 1, "首次 + 2 次重试 = 3 次尝试"


# ---------------------------------------------------------------------------
# 验收标准 7：模型侧不出现训练/微调/权重相关代码（X5）
# ---------------------------------------------------------------------------
def test_no_training_or_weight_code() -> None:
    adapters_dir = SRC / "forgepilot" / "adapters"
    forbidden = (
        "torch",
        "tensorflow",
        "transformers",
        "Trainer",
        "fine_tune",
        "finetune",
        "lora",
        "safetensors",
        ".pt",
        ".safetensors",
        ".ckpt",
    )
    offenders: list[str] = []
    for path in adapters_dir.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for marker in forbidden:
            if marker in text:
                offenders.append(f"{path.name}: {marker}")
    assert not offenders, f"适配器层出现训练/权重相关代码：{offenders}"


def test_strict_model_forbids_extra() -> None:
    with pytest.raises(ValidationError):
        StrictModel.model_validate({"unknown": 1})
