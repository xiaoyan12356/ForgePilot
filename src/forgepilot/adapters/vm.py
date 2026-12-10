"""云端 VM 适配器。

proposal A2：云端 VM 的来源未定（可能是内部调度平台，也可能是云厂商）。
因此只暴露「分配 / 释放 / 执行」三个动作，端点做成可配置。

design §8.2：VM 的失败**不熔断**（熔断列是「—」）—— 不可用的表现是
「环境不可用，可改派」，不是「熔断后快速失败」，因为改派是正常业务路径。
"""

from __future__ import annotations

from typing import ClassVar

from forgepilot.adapters.base import AdapterPolicy, RestAdapter, RestRequest, RestResponse
from forgepilot.adapters.circuit import CircuitConfig


class VmAdapter(RestAdapter):
    """云端执行环境适配器。"""

    name: ClassVar[str] = "vm"
    base_path: ClassVar[str] = "/api/v1"
    auth_header: ClassVar[str] = "Authorization"

    policy: ClassVar[AdapterPolicy] = AdapterPolicy(
        max_retries=3,
        circuit=CircuitConfig(enabled=False),
    )

    async def allocate(
        self,
        *,
        image: str,
        cpu: int,
        memory_mb: int,
        timeout_seconds: int,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """分配一台执行机。"""
        return await self.call(
            RestRequest(
                method="POST",
                path="/environments",
                body={
                    "image": image,
                    "cpu": cpu,
                    "memory_mb": memory_mb,
                    "timeout_seconds": timeout_seconds,
                },
                idempotency_key=idempotency_key,
            )
        )

    async def release(
        self,
        *,
        env_id: str,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """释放执行机。"""
        return await self.call(
            RestRequest(
                method="DELETE",
                path=f"/environments/{env_id}",
                idempotency_key=idempotency_key,
            )
        )

    async def execute(
        self,
        *,
        env_id: str,
        command_set: list[str],
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """在执行机上跑固定命令集。

        命令集来自白名单（ADR-007），调用方不得临时拼装命令。
        """
        return await self.call(
            RestRequest(
                method="POST",
                path=f"/environments/{env_id}/executions",
                body={"command_set": command_set},
                idempotency_key=idempotency_key,
            )
        )

    async def heartbeat(self, *, env_id: str) -> RestResponse:
        """查执行机存活状态（不重试、不熔断，只读探活）。"""
        return await self.call(
            RestRequest(
                method="GET",
                path=f"/environments/{env_id}",
                idempotency_key=f"heartbeat-{env_id}",
            )
        )
