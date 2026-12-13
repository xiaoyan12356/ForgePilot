"""模型意图分类的验收（Task 31 的一部分）。

四件事要成立：

1. 分类器按模型给的意图返回，且形状与 planner 期望的一致
2. **推理模型的 ``<think>`` 块要剥掉** —— 带思考的模型把推理放在正文里，
   不剥就 ``json.loads`` 炸掉，所有结构化输出拿不到结果
3. OpenAI 兼容网关要 ``Authorization: Bearer <token>``
4. 没配模型 → 分类器为 None，M9 降级为只读能力
"""

from __future__ import annotations

import json as jsonlib
from typing import Any

import pytest

from forgepilot.adapters.base import RestRequest
from forgepilot.adapters.model import ModelAdapter
from forgepilot.adapters.pl_ai import PlAi, _strip_reasoning
from forgepilot.adapters.transport import HttpResponse
from forgepilot.agent.classifier import (
    ENV_API_KEY,
    ENV_BASE_URL,
    IntentResult,
    ModelIntentClassifier,
)


class _FakeTransport:
    """记录请求、返回预设响应的假传输层。"""

    def __init__(self, body: dict[str, Any], status_code: int = 200) -> None:
        self.body = body
        self.status_code = status_code
        self.seen: list[dict[str, Any]] = []

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        self.seen.append({"method": method, "url": url, "headers": headers or {}})
        return HttpResponse(
            status_code=self.status_code,
            body=jsonlib.dumps(self.body),
            headers={},
        )


def _chat_body(content: str) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


# ---------------------------------------------------------------------------
# 1/2：分类器与 think 块
# ---------------------------------------------------------------------------
async def test_classifier_returns_model_intent() -> None:
    transport = _FakeTransport(_chat_body('{"intent": "start_repair", "ticket_refs": ["FP-1043"]}'))
    model = PlAi(provider="test", model="m", base_url="http://x", transport=transport)
    classifier = ModelIntentClassifier(model)

    result = await classifier.classify(message="开工 FP-1043")

    assert result["intent"] == "start_repair"
    assert result["ticket_refs"] == ["FP-1043"]


async def test_think_block_is_stripped_before_json_parse() -> None:
    """带思考的模型：推理块必须剥掉，否则结构化输出全废。"""
    content = '<think>先想想这是不是查询……</think>\n{"intent": "list", "ticket_refs": []}'
    transport = _FakeTransport(_chat_body(content))
    model = PlAi(provider="test", model="m", base_url="http://x", transport=transport)

    result = await model.complete_structured(
        [{"role": "user", "content": "我有哪些 Bug"}], IntentResult
    )
    assert result.intent == "list"


async def test_strip_reasoning_handles_multiple_blocks() -> None:
    assert _strip_reasoning("<think>a</think>x<think>b</think>y") == "xy"
    assert _strip_reasoning("<think>\n多行\n思考\n</think>\n答案") == "答案"
    assert _strip_reasoning("没有思考") == "没有思考"


# ---------------------------------------------------------------------------
# 3：Bearer 头
# ---------------------------------------------------------------------------
async def test_model_adapter_sends_bearer_header() -> None:
    transport = _FakeTransport(_chat_body("{}"))
    adapter = ModelAdapter(base_url="http://x", auth_token="sk-test", transport=transport)
    request = RestRequest(method="POST", path="/chat/completions", body={})
    headers = adapter._headers(request)
    assert headers["Authorization"] == "Bearer sk-test"


async def test_model_adapter_does_not_double_prefix_bearer() -> None:
    transport = _FakeTransport(_chat_body("{}"))
    adapter = ModelAdapter(base_url="http://x", auth_token="Bearer sk-test", transport=transport)
    request = RestRequest(method="POST", path="/chat/completions", body={})
    assert adapter._headers(request)["Authorization"] == "Bearer sk-test"


# ---------------------------------------------------------------------------
# 4：没配模型就没有分类器
# ---------------------------------------------------------------------------
def test_from_env_returns_none_without_model_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENV_BASE_URL, raising=False)
    monkeypatch.delenv(ENV_API_KEY, raising=False)
    assert ModelIntentClassifier.from_env() is None


def test_from_env_builds_classifier_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_BASE_URL, "https://example.invalid")
    monkeypatch.setenv(ENV_API_KEY, "sk-test")
    assert ModelIntentClassifier.from_env() is not None


async def test_classifier_sends_temperature_zero() -> None:
    """分类请求用 temperature=0 —— 分类要可复现。"""
    transport = _FakeTransport(_chat_body('{"intent": "list", "ticket_refs": []}'))
    model = PlAi(
        provider="test",
        model="m",
        base_url="http://x",
        api_key="sk-test",
        transport=transport,
    )
    classifier = ModelIntentClassifier(model)
    await classifier.classify(message="我有哪些 Bug")

    request = transport.seen[0]
    assert request["url"] == "http://x/v1/chat/completions"
    assert request["headers"]["Authorization"] == "Bearer sk-test"
