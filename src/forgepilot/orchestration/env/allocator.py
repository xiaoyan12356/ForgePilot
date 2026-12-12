"""执行环境分配（design §6.4 降级矩阵、§8.2「VM / 本地设备」行，Task 19）。

分配规则只有一条，但后果有三种：

1. **按 ``capacity`` 与 ``current_load`` 选环境**：优先选 ``type`` 匹配、
   ``status = ready`` 且 ``current_load < capacity`` 的环境；同类型内按
   ``current_load`` 升序（最空闲的优先），再按注册名（同负载时先注册的优先）。
2. **容量耗尽 → 任务保持「排队中」**：**不报错、不失败、不丢弃**。
   环境是稀缺资源，等待比失败好（design §6.3）。
3. **环境断连 → 任务转「环境不可用」，工单仍为「修复中」**：
   这是 design §6.4 明确的一档降级 —— 「不算失败，可改派」。
   因此本模块**不写** ``tickets.status``（唯一写入口在 M2）。

「环境不可用**不**计入修复失败统计」因此是**结构性**的：
任务状态落在 ``环境不可用`` 这个独立状态上，而不是 ``失败``，
按状态统计失败数时自然不会把它算进去。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import Task
from forgepilot.domain.events.publisher import ENVIRONMENT_UNAVAILABLE, EventPublisher
from forgepilot.orchestration.env.registry import (
    ENV_TYPE_LOCAL,
    ENV_TYPE_VM,
    STATUS_READY,
    EnvRecord,
    EnvRegistry,
)
from forgepilot.orchestration.scheduler.config import Clock
from forgepilot.orchestration.scheduler.queue import TaskQueue

#: 任务状态 —— 环境不可用（design §4.6 的任务状态枚举）
TASK_STATUS_ENV_UNAVAILABLE = "环境不可用"

#: 任务状态 —— 排队中
TASK_STATUS_QUEUED = "排队中"


@dataclass(frozen=True)
class AllocationResult:
    """一次分配的结果。"""

    #: 是否分配成功
    allocated: bool
    #: 选中的环境（未分配成功时为 None）
    env: EnvRecord | None = None
    #: 未能分配的原因（供日志与告警使用）
    reason: str = ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "allocated": self.allocated,
            "env_id": str(self.env.id) if self.env else None,
            "env_type": self.env.type if self.env else None,
            "reason": self.reason,
        }


class EnvAllocator:
    """把任务分配到执行环境。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        registry: EnvRegistry | None = None,
        queue: TaskQueue | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._session = session
        self._registry = registry or EnvRegistry(session, clock=clock)
        self._queue = queue or TaskQueue(session, clock=clock)
        self._clock = clock

    async def allocate(
        self,
        *,
        task_id: uuid.UUID,
        preferred_type: str | None = None,
    ) -> AllocationResult:
        """给任务分配一个执行环境。

        分配成功时**同时**占用环境的一个并发位（``current_load + 1``），
        并把任务推进到「执行中」。失败时任务**保持「排队中」**。
        """
        env = await self._pick(preferred_type)
        if env is None:
            return AllocationResult(allocated=False, reason="没有可用执行环境（容量已满或不可用）")

        acquired = await self._registry.acquire_slot(env.id)
        if not acquired:
            # 并发下另一个调度器刚好抢走了最后一个位 —— 重试一次即可，
            # 不视为失败（任务保持排队）
            env = await self._pick(preferred_type, exclude={env.id})
            if env is None:
                return AllocationResult(allocated=False, reason="执行环境并发位被抢占")
            acquired = await self._registry.acquire_slot(env.id)
            if not acquired:
                return AllocationResult(allocated=False, reason="执行环境并发位被抢占")

        deadline = await self._queue.ensure_timeout(task_id)
        await self._queue.mark_running(
            task_id,
            env_type=env.type,
            env_id=env.id,
            timeout_at=deadline,
        )
        return AllocationResult(allocated=True, env=env)

    async def mark_env_unavailable(
        self,
        *,
        task_id: uuid.UUID,
        env_id: uuid.UUID,
        reason: str,
        ticket_id: uuid.UUID | None = None,
    ) -> None:
        """环境断连：把任务转「环境不可用」，并释放环境并发位。

        **工单状态不动** —— 仍是「修复中」（design §6.4）。
        「环境不可用」是独立的任务状态，因此**不计入修复失败统计**。

        同时发一条 ``environment.unavailable`` 领域事件（design §3.4.2）——
        通知 worker 订阅了它，会按 design §7.3 的分级产生告警。
        本模块**不自己分级**：分级只在
        :func:`forgepilot.domain.notify.rules.classify_event` 一处发生。
        """
        await self._registry.release_slot(env_id)
        await self._session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(
                status=TASK_STATUS_ENV_UNAVAILABLE,
                error_code="ENVIRONMENT_UNAVAILABLE",
                error_detail={"reason": reason, "env_id": str(env_id)},
                locked_by=None,
                locked_until=None,
                updated_at=func.now(),
            )
        )
        await self._publish_unavailable(task_id=task_id, env_id=env_id, reason=reason)

    async def _publish_unavailable(
        self,
        *,
        task_id: uuid.UUID,
        env_id: uuid.UUID,
        reason: str,
    ) -> None:
        """发 ``environment.unavailable`` 事件（与状态变更同事务）。"""
        task = await self._queue.load_task(task_id)
        if task is None:
            return
        await EventPublisher(self._session).publish(
            event_type=ENVIRONMENT_UNAVAILABLE,
            aggregate_type="ticket",
            aggregate_id=task.ticket_id,
            payload={
                "ticket_id": str(task.ticket_id),
                "task_id": str(task_id),
                "env_id": str(env_id),
                "error_code": "ENVIRONMENT_UNAVAILABLE",
                "reason": reason,
            },
        )

    async def pick_env(self, preferred_type: str | None = None) -> EnvRecord | None:
        """选一个可用环境（不占用并发位）。"""
        return await self._pick(preferred_type)

    # -- 内部 ----------------------------------------------------------------
    async def _pick(
        self,
        preferred_type: str | None,
        *,
        exclude: set[uuid.UUID] | None = None,
    ) -> EnvRecord | None:
        """按 ``capacity`` 与 ``current_load`` 选环境。

        ``preferred_type`` 是**偏好**而不是限制 —— 本地执行器断连后需要
        改派云端 VM（Task 19 验收），因此指定类型但找不到时，
        仍会在其它类型里找（本地执行器单台不可用时必须能改派）。
        """
        candidates = [
            env
            for env in await self._registry.list_envs()
            if env.status == STATUS_READY
            and env.has_free_capacity
            and (exclude is None or env.id not in exclude)
        ]
        if not candidates:
            return None

        if preferred_type is not None:
            same_type = [env for env in candidates if env.type == preferred_type]
            if same_type:
                candidates = same_type
            else:
                # 偏好类型不可用 —— 退化到其它类型（改派），但记下来
                candidates = [env for env in candidates if env.type != ENV_TYPE_LOCAL] or candidates
        else:
            # 无偏好时**云端 VM 优先**：本地执行器只有一台且属于用户设备，
            # 默认占用它会让本机永远排队。
            vm_first = [env for env in candidates if env.type == ENV_TYPE_VM]
            if vm_first:
                candidates = vm_first

        # 最空闲优先；同负载时先注册的优先
        return sorted(candidates, key=lambda env: (env.current_load, env.name))[0]


__all__ = [
    "TASK_STATUS_ENV_UNAVAILABLE",
    "TASK_STATUS_QUEUED",
    "AllocationResult",
    "EnvAllocator",
]
