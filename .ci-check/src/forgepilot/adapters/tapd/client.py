"""TAPD 适配器（缺陷系统，只读同步 + 状态回写）。

design §2.3.7：本地 → TAPD 的回写白名单只有 4 个状态值，由调用方（M2 对账作业）
保证；本适配器只负责把请求发出去。
"""

from __future__ import annotations

from typing import ClassVar

from forgepilot.adapters.base import AdapterPolicy, RestAdapter, RestRequest, RestResponse
from forgepilot.adapters.circuit import CircuitConfig


class TapdAdapter(RestAdapter):
    """TAPD 缺陷系统适配器。"""

    name: ClassVar[str] = "tapd"
    base_path: ClassVar[str] = "/api"
    auth_header: ClassVar[str] = "X-Auth-Token"

    # design §8.2：TAPD 重试 3 次、熔断 5 次开；降级为「用旧投影 + 标注陈旧」
    policy: ClassVar[AdapterPolicy] = AdapterPolicy(
        max_retries=3,
        circuit=CircuitConfig(failure_threshold=5),
    )

    async def fetch_changed_issues(
        self,
        *,
        workspace_id: str,
        changed_since: str | None = None,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """拉取变更过的工单（增量同步用；changed_since 为空则全量）。"""
        query: dict[str, str] = {"workspace_id": workspace_id}
        if changed_since:
            query["changed_since"] = changed_since
        return await self.call(
            RestRequest(
                method="GET",
                path="/issues",
                query=query,
                idempotency_key=idempotency_key,
            )
        )

    async def fetch_issue(
        self,
        *,
        workspace_id: str,
        issue_id: str,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """拉取单张工单详情（正文、评论、附件）。"""
        return await self.call(
            RestRequest(
                method="GET",
                path=f"/issues/{issue_id}",
                query={"workspace_id": workspace_id},
                idempotency_key=idempotency_key,
            )
        )

    async def update_issue_status(
        self,
        *,
        workspace_id: str,
        issue_id: str,
        status: str,
        forgepilot_task_no: str,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """回写工单状态。

        ``status`` 必须已由 M2 按 §2.3.7 的回写白名单过滤 —— 适配器不再做第二次判断，
        避免两处白名单漂移。
        """
        return await self.call(
            RestRequest(
                method="PUT",
                path=f"/issues/{issue_id}/status",
                query={"workspace_id": workspace_id},
                body={"status": status, "forgepilot_task_no": forgepilot_task_no},
                idempotency_key=idempotency_key,
            )
        )
