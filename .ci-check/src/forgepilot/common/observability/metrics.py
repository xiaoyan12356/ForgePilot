"""指标（design §7.1 的三层）。

三层：

1. **请求层**：QPS / 时延分位 / 错误码分布
2. **任务层**：队列深度 / 等待时长 / **各步耗时** / 失败率
3. **依赖层**：适配器熔断状态 / CI 时长 / 模型时延与 token 用量

任务层的各步耗时带 ``ticket_no`` 标签，因此可以**按工单号查出一条任务的完整耗时分解**。
"""

from __future__ import annotations

import contextlib

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

from forgepilot.adapters.metrics import (  # noqa: F401 - 依赖层指标在此统一暴露
    MODEL_CALLS_TOTAL,
    MODEL_LATENCY,
    MODEL_TOKENS_TOTAL,
)

# --- 请求层 ---------------------------------------------------------------
HTTP_REQUESTS = Counter(
    "forgepilot_http_requests_total",
    "HTTP 请求总数",
    ("method", "path", "status"),
)

HTTP_LATENCY = Histogram(
    "forgepilot_http_request_duration_seconds",
    "HTTP 请求耗时",
    ("method", "path"),
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)

# --- 任务层 ---------------------------------------------------------------
TASK_STEP_DURATION = Histogram(
    "forgepilot_task_step_duration_seconds",
    "任务各步耗时（带 ticket_no 标签，可查单条任务的耗时分解）",
    ("ticket_no", "round", "step"),
    buckets=(0.5, 1, 2.5, 5, 10, 20, 40, 80, 160, 600, 1800),
)

TASK_QUEUE_DEPTH = Gauge(
    "forgepilot_task_queue_depth",
    "任务队列深度",
)

TASK_TOTAL = Counter(
    "forgepilot_tasks_total",
    "任务总数",
    ("status",),
)

TASK_WAIT_TIME = Histogram(
    "forgepilot_task_wait_seconds",
    "任务排队等待时长",
    buckets=(1, 5, 10, 30, 60, 300, 900),
)

# --- 事件层 -----------------------------------------------------------------
OUTBOX_DISPATCH = Counter(
    "forgepilot_outbox_dispatch_total",
    "outbox 事件投递总数",
    ("event_type", "outcome"),
)

OUTBOX_DISPATCH_LATENCY = Histogram(
    "forgepilot_outbox_dispatch_latency_seconds",
    "事件从写入 outbox 到投递完成的延迟",
    ("event_type",),
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)

# --- 对账层（proposal AC-10）------------------------------------------------
RECONCILE_RUNS = Counter(
    "forgepilot_reconcile_runs_total",
    "TAPD 状态对账作业总数",
    ("trigger", "status"),
)

RECONCILE_CONFLICTS = Counter(
    "forgepilot_reconcile_conflicts_total",
    "TAPD 状态对账冲突总数（按冲突类别）",
    ("kind",),
)

RECONCILE_CONSISTENCY = Gauge(
    "forgepilot_reconcile_consistency_rate",
    "最近一次对账的一致率（0~1）",
    ("trigger",),
)

# --- 通知层（design §7.3 告警分级）-------------------------------------------
NOTIFICATION_PRODUCED = Counter(
    "forgepilot_notifications_produced_total",
    "站内消息生成总数（按事件类型与告警级别）",
    ("event_type", "level"),
)

NOTIFICATION_DELIVERY = Counter(
    "forgepilot_notification_delivery_total",
    "通知投递总数（按事件类型与结果）",
    ("event_type", "outcome"),
)

NOTIFICATION_ALERTS = Counter(
    "forgepilot_notification_alerts_total",
    "告警总数（按级别）",
    ("level",),
)


def observe_outbox_dispatch(event_type: str, outcome: str) -> None:
    with contextlib.suppress(Exception):
        OUTBOX_DISPATCH.labels(event_type=event_type, outcome=outcome).inc()


def observe_outbox_dispatch_latency(event_type: str, latency_seconds: float) -> None:
    with contextlib.suppress(Exception):
        OUTBOX_DISPATCH_LATENCY.labels(event_type=event_type).observe(latency_seconds)


def observe_reconcile_run(trigger: str, status: str) -> None:
    """记一次对账作业的结果。"""
    with contextlib.suppress(Exception):
        RECONCILE_RUNS.labels(trigger=trigger, status=status).inc()


def observe_reconcile_conflict(kind: str) -> None:
    """记一条对账冲突。"""
    with contextlib.suppress(Exception):
        RECONCILE_CONFLICTS.labels(kind=kind).inc()


def observe_reconcile_consistency(trigger: str, rate: float | None) -> None:
    """记最近一次对账的一致率。"""
    if rate is None:
        return
    with contextlib.suppress(Exception):
        RECONCILE_CONSISTENCY.labels(trigger=trigger).set(rate)


def observe_step(ticket_no: str, round_no: int, step: str, duration_seconds: float) -> None:
    """记录一个任务步骤的耗时。"""
    with contextlib.suppress(Exception):
        TASK_STEP_DURATION.labels(ticket_no=ticket_no, round=str(round_no), step=step).observe(
            duration_seconds
        )


def observe_task(status: str) -> None:
    with contextlib.suppress(Exception):
        TASK_TOTAL.labels(status=status).inc()


def observe_notification_produced(event_type: str, level: str) -> None:
    """记一条站内消息的生成。"""
    with contextlib.suppress(Exception):
        NOTIFICATION_PRODUCED.labels(event_type=event_type, level=level).inc()


def observe_notification_delivery(event_type: str, outcome: str) -> None:
    """记一次通知投递的结果。"""
    with contextlib.suppress(Exception):
        NOTIFICATION_DELIVERY.labels(event_type=event_type, outcome=outcome).inc()


def observe_notification_alert(level: str) -> None:
    """记一次告警。"""
    with contextlib.suppress(Exception):
        NOTIFICATION_ALERTS.labels(level=level).inc()


def render_prometheus(registry: CollectorRegistry | None = None) -> str:
    """渲染 Prometheus 文本格式（/metrics 端点用）。"""
    from prometheus_client import REGISTRY as DEFAULT_REGISTRY
    from prometheus_client import generate_latest

    return generate_latest(registry or DEFAULT_REGISTRY).decode("utf-8")
