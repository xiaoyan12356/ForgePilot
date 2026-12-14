"""本地执行器适配器。

X11 红线：v1 只支持**单台已授权在线设备**，不做设备农场 —— 因此本适配器
只认一个设备标识，不提供设备池管理。

design §8.2：与 VM 同理，失败不熔断而是转「环境不可用，可改派」。
EDGE-18：设备断连时任务转入「环境不可用」而**不是**「修复失败」，工单仍在「修复中」。
"""

from __future__ import annotations

from typing import ClassVar

from forgepilot.adapters.base import AdapterPolicy, RestAdapter, RestRequest, RestResponse
from forgepilot.adapters.circuit import CircuitConfig


class LocalDeviceAdapter(RestAdapter):
    """本地已授权执行器适配器。"""

    name: ClassVar[str] = "local_device"
    base_path: ClassVar[str] = "/api/v1"
    auth_header: ClassVar[str] = "X-Device-Token"

    policy: ClassVar[AdapterPolicy] = AdapterPolicy(
        max_retries=3,
        circuit=CircuitConfig(enabled=False),
    )

    async def connect(
        self,
        *,
        device_id: str,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """与设备建立会话。"""
        return await self.call(
            RestRequest(
                method="POST",
                path="/sessions",
                body={"device_id": device_id},
                idempotency_key=idempotency_key,
            )
        )

    async def send_command(
        self,
        *,
        device_id: str,
        command_set: list[str],
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """在设备上跑固定命令集（白名单，ADR-007）。"""
        return await self.call(
            RestRequest(
                method="POST",
                path=f"/devices/{device_id}/executions",
                body={"command_set": command_set},
                idempotency_key=idempotency_key,
            )
        )

    async def disconnect(
        self,
        *,
        device_id: str,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """断开与设备的会话。"""
        return await self.call(
            RestRequest(
                method="DELETE",
                path=f"/devices/{device_id}/session",
                idempotency_key=idempotency_key,
            )
        )

    async def heartbeat(self, *, device_id: str) -> RestResponse:
        """查设备在线状态。

        探活不重试：设备离线是**正常状态**（EDGE-18），不是需要重试的瞬时故障。
        """
        return await self.call(
            RestRequest(
                method="GET",
                path=f"/devices/{device_id}",
                idempotency_key=f"heartbeat-{device_id}",
            )
        )
