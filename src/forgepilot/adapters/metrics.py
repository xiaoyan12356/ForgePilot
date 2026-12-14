"""适配器层指标（design §7.1 的依赖层）。

指标必须在**不抛异常**的前提下记录：指标写失败不能影响主流程。
"""

from __future__ import annotations

import contextlib

from prometheus_client import Counter, Gauge, Histogram

REQUEST_TOTAL = Counter(
    "forgepilot_adapter_requests_total",
    "适配器调用总数",
    ("adapter", "outcome"),
)

REQUEST_DURATION = Histogram(
    "forgepilot_adapter_request_duration_seconds",
    "适配器单次调用耗时",
    ("adapter",),
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)

RETRIES_TOTAL = Counter(
    "forgepilot_adapter_retries_total",
    "适配器调用重试次数",
    ("adapter",),
)

CIRCUIT_STATE = Gauge(
    "forgepilot_adapter_circuit_state",
    "适配器熔断状态（0=closed 1=half_open 2=open）",
    ("adapter",),
)

#: 模型调用与用量（design §7.1「依赖层：模型时延与 token 用量」）
MODEL_CALLS_TOTAL = Counter(
    "forgepilot_model_calls_total",
    "模型调用总数",
    ("provider", "model", "outcome"),
)

MODEL_TOKENS_TOTAL = Counter(
    "forgepilot_model_tokens_total",
    "模型 token 用量",
    ("provider", "model", "direction"),
)

MODEL_LATENCY = Histogram(
    "forgepilot_model_latency_seconds",
    "模型单次调用耗时",
    ("provider", "model"),
    buckets=(0.5, 1, 2.5, 5, 10, 20, 40, 60),
)

_CIRCUIT_GAUGE_VALUE = {"closed": 0.0, "half_open": 1.0, "open": 2.0}


def observe_request(adapter: str, outcome: str, duration_seconds: float) -> None:
    with contextlib.suppress(Exception):
        REQUEST_TOTAL.labels(adapter=adapter, outcome=outcome).inc()
        REQUEST_DURATION.labels(adapter=adapter).observe(duration_seconds)


def observe_retry(adapter: str) -> None:
    with contextlib.suppress(Exception):
        RETRIES_TOTAL.labels(adapter=adapter).inc()


def set_circuit_state(adapter: str, state: str) -> None:
    with contextlib.suppress(Exception):
        CIRCUIT_STATE.labels(adapter=adapter).set(_CIRCUIT_GAUGE_VALUE.get(state, 0.0))


def observe_model_call(provider: str, model: str, outcome: str) -> None:
    with contextlib.suppress(Exception):
        MODEL_CALLS_TOTAL.labels(provider=provider, model=model, outcome=outcome).inc()


def observe_model_tokens(provider: str, model: str, *, prompt: int, completion: int) -> None:
    with contextlib.suppress(Exception):
        if prompt:
            MODEL_TOKENS_TOTAL.labels(provider=provider, model=model, direction="prompt").inc(
                prompt
            )
        if completion:
            MODEL_TOKENS_TOTAL.labels(provider=provider, model=model, direction="completion").inc(
                completion
            )


def observe_model_latency(provider: str, model: str, duration_seconds: float) -> None:
    with contextlib.suppress(Exception):
        MODEL_LATENCY.labels(provider=provider, model=model).observe(duration_seconds)
