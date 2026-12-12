"""执行环境注册表（design §4.2.10 / §1.5，Task 19）。

``execution_envs`` 记录每个执行环境的 ``type`` / ``name`` / ``status`` /
``capacity`` / ``current_load`` / ``last_heartbeat``（design §4.2.10）。

两条业务约束：

1. **本地执行器只接受单台已授权设备接入**（proposal X11 / A11、design §1.5
   「本地执行器（单台）」）。因此注册一个 ``type = local`` 的环境时，
   如果已经存在另一个 ``local`` 环境，**第二次注册被拒绝**。
   这里的「授权」由注册时携带的 ``authorized`` 标记表达 ——
   没有授权标记的本地设备不得接入。
2. **心跳驱动可用性**：``last_heartbeat`` 超过阈值即视为断连。
   断连**不是失败**：任务转「环境不可用」，工单仍为「修复中」
   （design §6.4 降级矩阵「VM / 本地执行器」行）。

领域层返回 dataclass 记录，不返回 ORM 实体。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from forgepilot.adapters.db.models import ExecutionEnv
from forgepilot.orchestration.scheduler.config import Clock

#: 环境类型（design §4.2.10）
ENV_TYPE_VM = "vm"
ENV_TYPE_LOCAL = "local"
ENV_TYPES = (ENV_TYPE_VM, ENV_TYPE_LOCAL)

#: 环境状态
STATUS_READY = "ready"
STATUS_UNAVAILABLE = "unavailable"

#: 心跳超时（秒）—— 超过这个时间没心跳即视为断连。
#:
#: 取值理由：心跳周期通常 10s 量级，30s 容忍两次丢失；
#: 再长会让「设备被拔掉」这件事迟迟不被发现。
DEFAULT_HEARTBEAT_TIMEOUT_SECONDS = 30


class RegistrationRejectedError(Exception):
    """注册被拒绝。

    当前只有一种情形：**第二台本地设备接入**（proposal X11）。
    这是安全边界而非「暂时不可用」—— 因此用异常而不是状态码表达，
    调用方不应重试。
    """

    error_code = "ENV_REGISTRATION_REJECTED"


@dataclass(frozen=True)
class EnvRecord:
    """一个执行环境的读出结构（显式列投影，不是 ORM 实体）。"""

    id: uuid.UUID
    type: str
    name: str
    status: str
    capacity: int
    current_load: int
    last_heartbeat: datetime | None

    @property
    def has_free_capacity(self) -> bool:
        """是否还有空余容量。"""
        return self.current_load < self.capacity

    @property
    def free_slots(self) -> int:
        """剩余可并发数。"""
        return max(0, self.capacity - self.current_load)

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "type": self.type,
            "name": self.name,
            "status": self.status,
            "capacity": self.capacity,
            "current_load": self.current_load,
            "last_heartbeat": self.last_heartbeat.isoformat() if self.last_heartbeat else None,
        }


class EnvRegistry:
    """执行环境注册表。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        heartbeat_timeout_seconds: int = DEFAULT_HEARTBEAT_TIMEOUT_SECONDS,
        clock: Clock | None = None,
    ) -> None:
        self._session = session
        self._heartbeat_timeout = timedelta(seconds=heartbeat_timeout_seconds)
        self._clock = clock

    # -- 对外 ----------------------------------------------------------------
    async def register(
        self,
        *,
        type: str,
        name: str,
        capacity: int = 1,
        authorized: bool = False,
    ) -> EnvRecord:
        """注册一个执行环境。

        - ``type = local`` 必须 ``authorized=True``，且**全局只允许一台** ——
          第二台注册抛 :class:`RegistrationRejectedError`（proposal X11）。
        - ``type = vm`` 不受单设备限制；同名同类型重复注册时**更新**容量，
          而不是报错 —— VM 池扩容是正常操作。
        """
        if type not in ENV_TYPES:
            raise RegistrationRejectedError(f"未知执行环境类型 {type}")

        if type == ENV_TYPE_LOCAL:
            if not authorized:
                raise RegistrationRejectedError("本地执行器必须已授权才能接入")
            existing_local = (
                await self._session.execute(
                    select(ExecutionEnv.id).where(ExecutionEnv.type == ENV_TYPE_LOCAL).limit(1)
                )
            ).first()
            if existing_local is not None:
                # X11：只支持单台已授权本地设备
                raise RegistrationRejectedError("本地执行器只允许单台已授权设备接入")

        now = self._now()
        existing = (
            await self._session.execute(
                select(ExecutionEnv.id).where(ExecutionEnv.type == type, ExecutionEnv.name == name)
            )
        ).first()

        if existing is not None:
            await self._session.execute(
                update(ExecutionEnv)
                .where(ExecutionEnv.id == existing[0])
                .values(
                    capacity=capacity,
                    status=STATUS_READY,
                    last_heartbeat=now,
                    updated_at=func.now(),
                )
            )
            record = await self.load(existing[0])
            assert record is not None  # 刚更新过，必然存在
            return record

        env_id = uuid.uuid4()
        await self._session.execute(
            insert(ExecutionEnv).values(
                id=env_id,
                type=type,
                name=name,
                status=STATUS_READY,
                capacity=capacity,
                current_load=0,
                last_heartbeat=now,
                created_at=now,
                updated_at=now,
            )
        )
        record = await self.load(env_id)
        assert record is not None
        return record

    async def load(self, env_id: uuid.UUID) -> EnvRecord | None:
        """读一个环境。"""
        row = (
            await self._session.execute(
                select(
                    ExecutionEnv.id,
                    ExecutionEnv.type,
                    ExecutionEnv.name,
                    ExecutionEnv.status,
                    ExecutionEnv.capacity,
                    ExecutionEnv.current_load,
                    ExecutionEnv.last_heartbeat,
                ).where(ExecutionEnv.id == env_id)
            )
        ).one_or_none()
        if row is None:
            return None
        return EnvRecord(
            id=row.id,
            type=row.type,
            name=row.name,
            status=row.status,
            capacity=row.capacity,
            current_load=row.current_load,
            last_heartbeat=row.last_heartbeat,
        )

    async def list_envs(self, *, type: str | None = None) -> list[EnvRecord]:
        """列出环境（可按类型过滤）。"""
        stmt = select(
            ExecutionEnv.id,
            ExecutionEnv.type,
            ExecutionEnv.name,
            ExecutionEnv.status,
            ExecutionEnv.capacity,
            ExecutionEnv.current_load,
            ExecutionEnv.last_heartbeat,
        )
        if type is not None:
            stmt = stmt.where(ExecutionEnv.type == type)
        rows = (await self._session.execute(stmt.order_by(ExecutionEnv.created_at))).all()
        return [
            EnvRecord(
                id=row.id,
                type=row.type,
                name=row.name,
                status=row.status,
                capacity=row.capacity,
                current_load=row.current_load,
                last_heartbeat=row.last_heartbeat,
            )
            for row in rows
        ]

    async def heartbeat(self, env_id: uuid.UUID) -> EnvRecord | None:
        """上报心跳：刷新 ``last_heartbeat`` 并把状态恢复为 ``ready``。

        心跳回来即恢复可用 —— 设备重新插上就该能干活。
        """
        await self._session.execute(
            update(ExecutionEnv)
            .where(ExecutionEnv.id == env_id)
            .values(status=STATUS_READY, last_heartbeat=self._now(), updated_at=func.now())
        )
        return await self.load(env_id)

    async def mark_unavailable(self, env_id: uuid.UUID) -> EnvRecord | None:
        """把环境标为不可用（断连）。"""
        await self._session.execute(
            update(ExecutionEnv)
            .where(ExecutionEnv.id == env_id)
            .values(status=STATUS_UNAVAILABLE, updated_at=func.now())
        )
        return await self.load(env_id)

    async def sweep_stale(self, *, now: datetime | None = None) -> list[EnvRecord]:
        """把心跳超时的环境标为不可用，返回被标掉的环境。

        「断连」是**外部事实**（设备被拔了），不是某次任务的失败 ——
        因此这里只改环境状态，**不动任何任务**；任务转「环境不可用」
        由 :mod:`forgepilot.orchestration.env.allocator` 在分配时判定。
        """
        moment = now or self._now()
        deadline = moment - self._heartbeat_timeout
        rows = (
            await self._session.execute(
                select(ExecutionEnv.id).where(
                    ExecutionEnv.status == STATUS_READY,
                    ExecutionEnv.last_heartbeat.is_not(None),
                    ExecutionEnv.last_heartbeat < deadline,
                )
            )
        ).all()
        stale_ids = [row[0] for row in rows]
        if not stale_ids:
            return []
        await self._session.execute(
            update(ExecutionEnv)
            .where(ExecutionEnv.id.in_(stale_ids))
            .values(status=STATUS_UNAVAILABLE, updated_at=func.now())
        )
        return [record for record in await self.list_envs() if record.id in set(stale_ids)]

    async def acquire_slot(self, env_id: uuid.UUID) -> bool:
        """占用一个并发位（``current_load + 1``）。

        返回是否成功 —— 失败即容量已满。
        """
        env = await self.load(env_id)
        if env is None or env.status != STATUS_READY or not env.has_free_capacity:
            return False
        result = cast(
            "CursorResult[Any]",
            await self._session.execute(
                update(ExecutionEnv)
                .where(
                    ExecutionEnv.id == env_id,
                    ExecutionEnv.status == STATUS_READY,
                    ExecutionEnv.current_load < ExecutionEnv.capacity,
                )
                .values(current_load=ExecutionEnv.current_load + 1, updated_at=func.now())
            ),
        )
        return bool(result.rowcount)

    async def release_slot(self, env_id: uuid.UUID) -> None:
        """释放一个并发位。"""
        await self._session.execute(
            update(ExecutionEnv)
            .where(ExecutionEnv.id == env_id, ExecutionEnv.current_load > 0)
            .values(current_load=ExecutionEnv.current_load - 1, updated_at=func.now())
        )

    async def count_by_type(self, type: str) -> int:
        """某类型环境的数量（本地执行器单设备判定用）。"""
        return int(
            (
                await self._session.execute(
                    select(func.count()).select_from(ExecutionEnv).where(ExecutionEnv.type == type)
                )
            ).scalar_one()
        )

    # -- 内部 ----------------------------------------------------------------
    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        return datetime.now(UTC)


__all__ = [
    "DEFAULT_HEARTBEAT_TIMEOUT_SECONDS",
    "ENV_TYPES",
    "ENV_TYPE_LOCAL",
    "ENV_TYPE_VM",
    "STATUS_READY",
    "STATUS_UNAVAILABLE",
    "EnvRecord",
    "EnvRegistry",
    "RegistrationRejectedError",
]
