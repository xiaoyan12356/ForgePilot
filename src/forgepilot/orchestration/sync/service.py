"""TAPD 同步作业（design §1.4.1 / §2.3.7）。

职责边界：

- **拉取**：增量（按变更时间）或全量地从 TAPD 取工单
- **折算**：按 §2.3.7 的映射表把 TAPD 状态折算成本地状态；未收录状态落冲突分支
- **落投影**：写入工单投影并发出 ``ticket.synced`` 事件（同事务）
- **回写**：本地状态 → TAPD，只回写白名单里的 4 个值，且携带 ForgePilot 任务号

降级（design §8.2 的 TAPD 行）：TAPD 不可用时**用旧投影**——同步失败**不改动任何
已有投影**，因此已同步的工单仍可查询；失败被记进报告并产生告警。
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Principal
from forgepilot.adapters.errors import AdapterError
from forgepilot.adapters.tapd import TapdAdapter, map_tapd_status, tapd_value_for
from forgepilot.domain.errors import TicketStateInvalidError
from forgepilot.domain.tickets.repository import TicketProjection, TicketRepository
from forgepilot.domain.tickets.state_machine import TicketStateMachine


@dataclass(frozen=True)
class SyncConflict:
    """一次状态折算冲突。"""

    ticket_no: str
    tapd_status: str
    reason: str


@dataclass(frozen=True)
class SyncReport:
    """一次同步的结果。"""

    total: int = 0
    updated: int = 0
    skipped: int = 0
    conflicts: tuple[SyncConflict, ...] = ()
    failures: tuple[str, ...] = ()
    degraded: bool = False
    duration_seconds: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.failures


class SyncService:
    """TAPD → 本地的同步作业。"""

    def __init__(
        self,
        session: AsyncSession,
        adapter: TapdAdapter,
        *,
        workspace_id: str,
        clock: Any = time.monotonic,
    ) -> None:
        self._session = session
        self._adapter = adapter
        self._workspace_id = workspace_id
        self._clock = clock
        self._repository = TicketRepository(session)
        self._state_machine = TicketStateMachine(session)

    async def sync(self, *, changed_since: str | None = None) -> SyncReport:
        """执行一次同步。

        ``changed_since`` 为空表示全量。**同步失败不影响已有投影**。
        """
        started = self._clock()
        try:
            response = await self._adapter.fetch_changed_issues(
                workspace_id=self._workspace_id,
                changed_since=changed_since,
                idempotency_key=f"tapd-sync-{changed_since or 'full'}",
            )
        except AdapterError as exc:
            # 降级：用旧投影（不改动任何已有数据），记录失败
            return SyncReport(
                failures=(f"TAPD 不可用：{exc}",),
                degraded=True,
                duration_seconds=self._clock() - started,
            )

        issues = _extract_issues(response.body)
        conflicts: list[SyncConflict] = []
        failures: list[str] = []
        updated = 0
        skipped = 0

        for issue in issues:
            ticket_no = str(issue.get("ticket_no") or issue.get("id") or "")
            if not ticket_no:
                failures.append("TAPD 返回了一条没有工单号的记录")
                continue
            tapd_status = str(issue.get("status", ""))
            try:
                local = await self._repository.get_by_no(ticket_no)
                result = map_tapd_status(tapd_status, local_status=local.status if local else None)
                if result.conflict:
                    conflicts.append(
                        SyncConflict(
                            ticket_no=ticket_no,
                            tapd_status=tapd_status,
                            reason=result.reason,
                        )
                    )
                    skipped += 1
                    continue
                if local is not None and local.status == result.local_status:
                    skipped += 1
                    continue
                owner_id = await self._resolve_owner(issue)
                if owner_id is None:
                    failures.append(f"{ticket_no}：负责人 {issue.get('owner')} 未在账号镜像中找到")
                    continue

                if local is not None:
                    # 已有工单：状态变更一律走状态机的「外部驱动流转」通道
                    # （唯一写入口，design AC-02）。被拒绝的组合记为冲突，不自动改。
                    try:
                        await self._state_machine.apply_external_status(
                            ticket_id=local.id,
                            target_status=result.local_status or "",
                            reason=result.reason,
                            expected_version=local.version,
                        )
                    except TicketStateInvalidError as exc:
                        conflicts.append(
                            SyncConflict(
                                ticket_no=ticket_no,
                                tapd_status=tapd_status,
                                reason=exc.message,
                            )
                        )
                        skipped += 1
                        continue

                await self._repository.upsert_projection(
                    _to_projection(issue, result.local_status or "", result.external_closed),
                    owner_principal_id=owner_id,
                )
                updated += 1
            except Exception as exc:
                failures.append(f"{ticket_no}：{exc}")

        return SyncReport(
            total=len(issues),
            updated=updated,
            skipped=skipped,
            conflicts=tuple(conflicts),
            failures=tuple(failures),
            duration_seconds=self._clock() - started,
        )

    async def write_back_status(
        self,
        *,
        issue_id: str,
        local_status: str,
        forgepilot_task_no: str,
    ) -> bool:
        """把本地状态回写到 TAPD。

        只回写白名单里的 4 个值；其余一律不回写（防止双向同步互相覆盖）。
        返回是否真的回写了。
        """
        tapd_status = tapd_value_for(local_status)
        if tapd_status is None:
            return False
        await self._adapter.update_issue_status(
            workspace_id=self._workspace_id,
            issue_id=issue_id,
            status=tapd_status,
            forgepilot_task_no=forgepilot_task_no,
            idempotency_key=f"tapd-writeback-{forgepilot_task_no}-{issue_id}",
        )
        return True

    async def _resolve_owner(self, issue: dict[str, Any]) -> uuid.UUID | None:
        external_id = issue.get("owner")
        if not external_id:
            return None
        row = (
            await self._session.execute(
                select(Principal.id).where(Principal.external_id == str(external_id))
            )
        ).one_or_none()
        return None if row is None else row[0]


def _extract_issues(payload: Any) -> list[dict[str, Any]]:
    """从 TAPD 响应里取出工单列表。"""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    issues = payload.get("issues")
    if isinstance(issues, list):
        return [item for item in issues if isinstance(item, dict)]
    return []


def _to_projection(
    issue: dict[str, Any], local_status: str, external_closed: bool
) -> TicketProjection:
    return TicketProjection(
        ticket_no=str(issue.get("ticket_no") or issue.get("id") or ""),
        title=str(issue.get("title") or ""),
        module=str(issue.get("module") or issue.get("workspace_name") or ""),
        status=local_status,
        owner_external_id=str(issue.get("owner") or ""),
        tapd_status_raw=str(issue.get("status") or ""),
        tapd_workspace_id=str(issue.get("workspace_id") or "") or None,
        external_closed=external_closed,
        external_execution=bool(issue.get("external_execution")),
        base_commit=issue.get("base_commit"),
        target_repo=issue.get("target_repo"),
        target_branch=issue.get("target_branch"),
    )
