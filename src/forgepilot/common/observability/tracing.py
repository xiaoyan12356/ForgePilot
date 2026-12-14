"""链路追踪（design §7.1）。

trace_id 贯穿：客户端请求 → M1 → M2 → 事件 → M3/M4 → M5 → 适配器 → CI。

跨进程传播用 **W3C ``traceparent``** 头：入口解析或生成，事件信封带上，
下游（CI、模型、Git）再作为请求头带出去 —— 链条不断。
"""

from __future__ import annotations

import os
import uuid
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from forgepilot.common.trace import current_request_id

#: W3C traceparent 头
TRACEPARENT_HEADER = "traceparent"

_PROPAGATOR = TraceContextTextMapPropagator()


def configure_tracing(service_name: str, *, endpoint: str | None = None) -> TracerProvider:
    """配置 OpenTelemetry。

    未配置 OTLP endpoint 时只建 TracerProvider（不导出），本地开发不会因为
    缺收集端而报错。
    """
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)
    if endpoint:
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )
        except ImportError as exc:
            raise RuntimeError("配置了 OTLP 采集端但未安装 opentelemetry-exporter-otlp") from exc

        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint.rstrip('/')}/v1/traces"))
        )
    trace.set_tracer_provider(provider)
    return provider


def current_trace_id() -> str | None:
    """当前 trace id。

    优先取 OpenTelemetry 的活动 span；没有活动 span 时退回请求上下文里的
    request_id —— 保证「同一次请求的所有日志与事件都带同一个 id」。
    """
    span = trace.get_current_span()
    context = span.get_span_context()
    if context.is_valid and context.trace_id:
        return format(context.trace_id, "032x")
    return current_request_id()


def inject_trace_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    """把当前 trace 注入到出站请求头（下游因此能接上同一条链）。"""
    carrier: dict[str, str] = dict(headers or {})
    _PROPAGATOR.inject(carrier)
    trace_id = current_trace_id()
    if TRACEPARENT_HEADER not in carrier and trace_id:
        carrier[TRACEPARENT_HEADER] = _manual_traceparent(trace_id)
    return carrier


def extract_trace_headers(headers: dict[str, str]) -> str | None:
    """从入站请求头解析 trace id。"""
    context = _PROPAGATOR.extract(headers)
    span_context = trace.get_current_span(context).get_span_context()
    if span_context.is_valid and span_context.trace_id:
        return format(span_context.trace_id, "032x")
    return headers.get(TRACEPARENT_HEADER)


def _manual_traceparent(trace_id: str) -> str:
    """手工拼一个 traceparent（没有活动 span 时的兜底）。"""
    return f"00-{trace_id}-{uuid.uuid4().hex[:16]}-01"


def trace_context_from_env() -> dict[str, Any]:
    """从环境变量读采集端配置（OTEL_EXPORTER_OTLP_ENDPOINT 等）。"""
    return {
        "endpoint": os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"),
        "service_name": os.environ.get("OTEL_SERVICE_NAME", "forgepilot"),
    }
