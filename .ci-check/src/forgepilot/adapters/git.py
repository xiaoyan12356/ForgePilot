"""代码托管适配器（分支 / commit / PR / 合入）。

proposal A1：Git 平台尚未确定（可能对接 GitLab / GitHub / 企业自建）。
因此端点路径做成可覆盖的 ``base_path``，换供应商是**改配置**而不是改代码；
X3 红线要求只对接既有平台，不自建仓库。
"""

from __future__ import annotations

from typing import ClassVar

from forgepilot.adapters.base import AdapterPolicy, RestAdapter, RestRequest, RestResponse
from forgepilot.adapters.circuit import CircuitConfig


class GitAdapter(RestAdapter):
    """代码托管平台适配器。"""

    name: ClassVar[str] = "git"
    #: GitLab 风格路径前缀；换平台时覆盖此值
    base_path: ClassVar[str] = "/api/v4"
    auth_header: ClassVar[str] = "PRIVATE-TOKEN"

    # design §8.2：Git 重试 3 次、熔断 5 次开；失败时产物保留在沙箱可重试
    policy: ClassVar[AdapterPolicy] = AdapterPolicy(
        max_retries=3,
        circuit=CircuitConfig(failure_threshold=5),
    )

    async def create_branch(
        self,
        *,
        project: str,
        branch: str,
        base_commit: str,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """建分支（固定命名 ``forgepilot/<ticket_no>``，便于回溯）。"""
        return await self.call(
            RestRequest(
                method="POST",
                path=f"/projects/{project}/repository/branches",
                body={"branch": branch, "ref": base_commit},
                idempotency_key=idempotency_key,
            )
        )

    async def push_commit(
        self,
        *,
        project: str,
        branch: str,
        commit_message: str,
        actions: list[dict[str, str]],
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """推 commit（由 M5 宿主在沙箱内产出的改动提交）。"""
        return await self.call(
            RestRequest(
                method="POST",
                path=f"/projects/{project}/repository/commits",
                body={
                    "branch": branch,
                    "commit_message": commit_message,
                    "actions": actions,
                },
                idempotency_key=idempotency_key,
            )
        )

    async def create_pull_request(
        self,
        *,
        project: str,
        source_branch: str,
        target_branch: str,
        title: str,
        description: str,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """开 PR（交付物）。"""
        return await self.call(
            RestRequest(
                method="POST",
                path=f"/projects/{project}/merge_requests",
                body={
                    "source_branch": source_branch,
                    "target_branch": target_branch,
                    "title": title,
                    "description": description,
                },
                idempotency_key=idempotency_key,
            )
        )

    async def get_pull_request(
        self,
        *,
        project: str,
        pr_no: str,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """回读 PR 状态（用于外部合入检测，EDGE-13）。"""
        return await self.call(
            RestRequest(
                method="GET",
                path=f"/projects/{project}/merge_requests/{pr_no}",
                idempotency_key=idempotency_key,
            )
        )

    async def merge_pull_request(
        self,
        *,
        project: str,
        pr_no: str,
        sha: str | None = None,
        idempotency_key: str | None = None,
    ) -> RestResponse:
        """执行合入。

        **只能由人的请求触发**（X4 不做自动合入）；合入子状态机由 M7 维护。
        """
        body: dict[str, object] = {"should_remove_source_branch": False}
        if sha:
            body["sha"] = sha
        return await self.call(
            RestRequest(
                method="PUT",
                path=f"/projects/{project}/merge_requests/{pr_no}/merge",
                body=body,
                idempotency_key=idempotency_key,
            )
        )
