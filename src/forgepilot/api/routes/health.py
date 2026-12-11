"""健康探针（design §7.2）。

三档：

- ``/healthz`` —— **存活**（liveness）：进程还在就返回 200
- ``/readyz`` —— **就绪**（readiness）：DB 可连 + outbox 可写 + KMS 可达
- ``/healthz/deep`` —— **深度**：各适配器的熔断状态矩阵

**降级不摘流量**：单个适配器熔断**不**让 ``/readyz`` 失败（design §7.2）——
熔断是适配器级的事，不该把整个 API 摘掉。
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["health"])

#: 就绪检查项：名字 → 检查函数
ReadinessCheck = Callable[[AsyncSession], Awaitable[tuple[bool, str]]]


@dataclass
class ReadinessResult:
    name: str
    ok: bool
    detail: str

    def to_payload(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


async def check_database(session: AsyncSession) -> tuple[bool, str]:
    """DB 可连。"""
    try:
        await session.execute(text("SELECT 1"))
    except Exception as exc:
        return False, f"数据库不可用：{exc}"
    return True, "ok"


async def check_outbox_writable(session: AsyncSession) -> tuple[bool, str]:
    """outbox 可写 —— 只写不读，确认事件通道没有被卡死。"""
    try:
        await session.execute(
            text(
                "insert into outbox_events (event_id, type, version, aggregate_type, "
                "aggregate_id, payload, created_at, attempts) "
                "values (:event_id, 'health.probe', 1, 'probe', 'probe', '{}'::jsonb, now(), 0)"
            ),
            {"event_id": uuid.uuid4()},
        )
        await session.execute(text("delete from outbox_events where type = 'health.probe'"))
    except Exception as exc:
        return False, f"outbox 不可写：{exc}"
    return True, "ok"


async def check_kms_reachable(session: AsyncSession) -> tuple[bool, str]:
    """KMS 可达。

    v1 没有独立的 KMS 适配器，未配置探测地址时**视为就绪**（但要在 detail 里
    说明），配置了就真探一次。
    """
    import os

    endpoint = os.environ.get("FORGEPILOT_KMS_HEALTH_URL")
    if not endpoint:
        return True, "未配置 KMS 探测地址，跳过"
    try:
        import httpx

        async with httpx.AsyncClient(timeout=3.0) as client:
            response = await client.get(endpoint)
        if response.status_code >= 500:
            return False, f"KMS 返回 {response.status_code}"
    except Exception as exc:
        return False, f"KMS 不可达：{exc}"
    return True, "ok"


DEFAULT_CHECKS: tuple[tuple[str, ReadinessCheck], ...] = (
    ("database", check_database),
    ("outbox", check_outbox_writable),
    ("kms", check_kms_reachable),
)


@router.get("/healthz")
async def healthz() -> dict[str, Any]:
    """存活探针：进程还在就返回 200。"""
    return {"data": {"status": "alive"}}


@router.get("/readyz")
async def readyz(request: Request) -> Response:
    """就绪探针：DB 可连 + outbox 可写 + KMS 可达。"""
    results: list[ReadinessResult] = []
    async with request.app.state.session_factory() as session:
        for name, check in DEFAULT_CHECKS:
            ok, detail = await check(session)
            results.append(ReadinessResult(name=name, ok=ok, detail=detail))

    healthy = all(result.ok for result in results)
    payload = {
        "data": {
            "status": "ready" if healthy else "not_ready",
            "checks": [result.to_payload() for result in results],
        }
    }
    return Response(
        content=__import__("json").dumps(payload, ensure_ascii=False),
        status_code=200 if healthy else 503,
        media_type="application/json",
    )


@router.get("/healthz/deep")
async def healthz_deep(request: Request) -> dict[str, Any]:
    """深度健康：各适配器的熔断状态矩阵。

    **适配器熔断不影响就绪**（降级不摘流量），这里只是把状态如实暴露出来。
    """
    adapters: dict[str, Any] = {}
    registry = getattr(request.app.state, "adapters", None) or {}
    for name, adapter in registry.items():
        health = adapter.health
        adapters[name] = {
            "healthy": health.healthy,
            "circuit_state": health.circuit_state,
            **dict(health.detail),
        }
    return {"data": {"status": "alive", "adapters": adapters}}


@router.get("/metrics")
async def metrics() -> Response:
    """Prometheus 文本格式的指标。"""
    from forgepilot.common.observability.metrics import render_prometheus

    return Response(content=render_prometheus(), media_type="text/plain; version=0.0.4")
