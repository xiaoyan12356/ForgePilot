"""CI 适配器（触发流水线、取运行结果）。

X2 红线：只**调用**既有 CI 跑固定命令集，不自建流水线编排 —— 因此本适配器
只提供「触发一次运行」与「读一次运行结果」两个动作。
"""

from __future__ import annotations

from typing import ClassVar

from forgepilot.adapters.base import AdapterPolicy, RestAdapter, RestRequest, RestResponse
from forgepilot.adapters.circuit import CircuitConfig


class CiAdapter(RestAdapter):
    """CI 流水线适配器。"""

    name: ClassVar[str] = "ci"
    base_path: ClassVar[str] = "/api/v4"
    auth_header: ClassVar[str] = "PRIVATE-TOKEN"

    # design §8.2：CI 重试 2 次、熔断 3 次开；降级为 overall=UNVERIFIABLE
    policy: ClassVar[AdapterPolicy] = AdapterPolicy(
        max_retries=2,
        circuit=CircuitConfig(failure_threshold=3),
    )

    async def trigger_run(
        self,
        *,
        project: str,
        ref: str,
        command_set: list[str],
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """触发一次流水线运行（固定命令集，不允许临时拼装命令）。"""
        return await self.call(
            RestRequest(
                method="POST",
                path=f"/projects/{project}/pipeline",
                body={
                    "ref": ref,
                    "variables": [
                        {"key": "COMMAND_SET", "value": ",".join(command_set)},
                    ],
                },
                idempotency_key=idempotency_key,
            )
        )

    async def get_run(
        self,
        *,
        project: str,
        run_id: str,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """读取一次运行的状态与报告指针。"""
        return await self.call(
            RestRequest(
                method="GET",
                path=f"/projects/{project}/pipelines/{run_id}",
                idempotency_key=idempotency_key,
            )
        )

    async def get_run_report(
        self,
        *,
        project: str,
        run_id: str,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """读取运行的报告（测试报告、覆盖率等产物）。"""
        return await self.call(
            RestRequest(
                method="GET",
                path=f"/projects/{project}/pipelines/{run_id}/jobs",
                idempotency_key=idempotency_key,
            )
        )
