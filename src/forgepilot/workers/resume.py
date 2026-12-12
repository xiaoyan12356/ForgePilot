"""断点续跑（design §7.4「续跑用例」门禁 / §1.4.2，Task 20）。

宿主进程被 ``kill -9`` 之后，任务卡在「执行中」且租约还在。续跑靠三件事
把它救回来：

1. **租约回收**：租约到期后任务回到「排队中」（:mod:`...scheduler.queue`），
   可被重新抢占 —— 这条路径**就是**「kill -9 之后」的恢复路径。
2. **轮次不重置**：``ticket_rounds.round_no`` 是**轮次**的编号，
   由工单状态机在 ``start_repair`` / ``request_changes`` 时开轮次时写入。
   续跑**不是新一轮修复**（返修才是），因此**不得**新建轮次、
   不得重置 ``round_no``。
3. **不产生第二个 PR**：PR 绑定轮次（``prs.round_no``），同一轮只有一个 PR。
   续跑若新建轮次，就会多出一个 PR —— 这正是 design §7.4 那条门禁要拦的。

因此本模块**只做三件事**：

- 把「环境不可用」/「已熔断」的任务放回队列（改派 / 续跑）；
- 续跑时**复用同一轮次**，并把任务重新指向指定的执行环境；
- 清理续跑前的执行痕迹（租约、错误码），但**不动**轮次与 PR。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from forgepilot.adapters.db.models import Pr, Task, TicketRound
from forgepilot.common.observability.logging import log_event
from forgepilot.orchestration.scheduler.config import Clock
from forgepilot.orchestration.scheduler.queue import TaskQueue

logger = logging.getLogger(__name__)

#: 可以被续跑 / 改派的任务状态
#:
#: 「排队中」不在此列 —— 它是**回收之后**的状态，由
#: :meth:`ResumeService.reclaim_and_resume` 走另一条路径（那里已经
#: 由租约回收把状态置回「排队中」，本方法只负责清理执行痕迹）。
RESUMABLE_TASK_STATUSES = ("环境不可用", "已熔断", "失败", "已中止", "暂停中")

#: 任务状态 —— 排队中
TASK_STATUS_QUEUED = "排队中"


@dataclass
class ResumeReport:
    """一次续跑操作的结果。"""

    #: 被续跑的任务 id
    task_id: uuid.UUID | None = None
    #: 是否续跑成功
    resumed: bool = False
    #: 续跑使用的轮次（**不重置**）
    round_no: int | None = None
    #: 改派到的执行环境类型
    env_type: str | None = None
    #: 改派到的执行环境 id
    env_id: uuid.UUID | None = None
    #: 该轮次已有的 PR 数（续跑前后应保持不变）
    pr_count: int = 0
    #: 说明
    detail: str = ""
    #: 附加信息
    extra: dict[str, Any] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            "task_id": str(self.task_id) if self.task_id else None,
            "resumed": self.resumed,
            "round": self.round_no,
            "env_type": self.env_type,
            "env_id": str(self.env_id) if self.env_id else None,
            "pr_count": self.pr_count,
            "detail": self.detail,
        }


class ResumeService:
    """任务的续跑与改派。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        clock: Clock | None = None,
    ) -> None:
        self._session = session
        self._clock = clock

    # -- 对外 ----------------------------------------------------------------
    async def resume(
        self,
        *,
        task_id: uuid.UUID,
        env_type: str | None = None,
        env_id: uuid.UUID | None = None,
    ) -> ResumeReport:
        """把任务放回队列等待重新派发。

        **不改轮次、不新建轮次、不动 PR** —— 续跑的是同一个轮次的剩余工作。

        ``env_type`` / ``env_id`` 用于**改派**：本地执行器断连后改派到
        云端 VM（Task 19 验收）。给了 ``env_type`` 就把任务的偏好环境改成它，
        调度器下一次分配时就会选那个类型。
        """
        row = (
            await self._session.execute(
                select(
                    Task.id,
                    Task.ticket_id,
                    Task.round_no,
                    Task.status,
                    Task.env_type,
                    Task.env_id,
                    Task.attempt,
                ).where(Task.id == task_id)
            )
        ).one_or_none()
        if row is None:
            return ResumeReport(task_id=task_id, detail="任务不存在")

        if row.status not in RESUMABLE_TASK_STATUSES and row.status != TASK_STATUS_QUEUED:
            return ResumeReport(
                task_id=task_id,
                round_no=row.round_no,
                detail=f"任务状态「{row.status}」不可续跑",
            )

        values: dict[str, Any] = {
            "status": TASK_STATUS_QUEUED,
            "locked_by": None,
            "locked_until": None,
            "available_at": self._now(),
            "error_code": None,
            "error_detail": None,
            "updated_at": func.now(),
        }
        if env_type is not None:
            values["env_type"] = env_type
        if env_id is not None:
            values["env_id"] = env_id

        await self._session.execute(update(Task).where(Task.id == task_id).values(**values))

        pr_count = await self._pr_count(row.ticket_id, row.round_no)
        log_event(
            logger,
            "task.resumed",
            level=logging.INFO,
            task_id=str(task_id),
            round_no=row.round_no,
        )
        return ResumeReport(
            task_id=task_id,
            resumed=True,
            round_no=row.round_no,
            env_type=env_type or row.env_type,
            env_id=env_id,
            pr_count=pr_count,
            detail="任务已放回队列，等待重新派发",
        )

    async def reclaim_and_resume(
        self,
        *,
        now: datetime | None = None,
        env_type: str | None = None,
    ) -> list[ResumeReport]:
        """回收租约到期的任务并放回队列（**kill -9 之后的恢复路径**）。

        宿主进程被 ``kill -9`` 时不会释放租约 —— 租约到期是唯一的兜底。
        回收后任务回到「排队中」，可被重新抢占派发。

        **轮次不重置、PR 数量不变** —— 这是 design §7.4 的续跑门禁要求。
        """
        moment = now or self._now()
        queue = TaskQueue(self._session, clock=self._clock)
        reclaimed_ids = await queue.reclaim_expired_ids(now=moment)
        if not reclaimed_ids:
            return []

        reports: list[ResumeReport] = []
        for task_id in reclaimed_ids:
            reports.append(await self.resume(task_id=task_id, env_type=env_type))
        return reports

    async def current_round(self, ticket_id: uuid.UUID) -> int | None:
        """该工单当前的轮次号。

        续跑后这个值**不得变化** —— 它是「没有开新轮次」的可核对凭据。
        """
        row = (
            await self._session.execute(
                select(func.max(TicketRound.round_no)).where(TicketRound.ticket_id == ticket_id)
            )
        ).one()
        return None if row[0] is None else int(row[0])

    async def round_count(self, ticket_id: uuid.UUID) -> int:
        """该工单已开的轮次总数（续跑前后应保持不变）。"""
        return int(
            (
                await self._session.execute(
                    select(func.count())
                    .select_from(TicketRound)
                    .where(TicketRound.ticket_id == ticket_id)
                )
            ).scalar_one()
        )

    async def _pr_count(self, ticket_id: uuid.UUID, round_no: int) -> int:
        """该轮次已有的 PR 数。"""
        return int(
            (
                await self._session.execute(
                    select(func.count())
                    .select_from(Pr)
                    .where(Pr.ticket_id == ticket_id, Pr.round_no == round_no)
                )
            ).scalar_one()
        )

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        return datetime.now(UTC)


class ResumeWorker:
    """续跑 worker（常驻进程的一层）。

    它的职责只有一件：**把卡住的任务救回队列**。它不派发任务 ——
    派发是调度器的事（:mod:`forgepilot.workers.scheduler`）。
    这样「回收」与「派发」不会互相牵连：一个调度器挂了不影响续跑。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        *,
        clock: Clock | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._clock = clock

    async def run_once(
        self,
        *,
        now: datetime | None = None,
        session: AsyncSession | None = None,
    ) -> list[ResumeReport]:
        """跑一轮：回收租约到期的任务并放回队列。"""
        if session is not None:
            return await self._recover(session, now=now)
        if self._session_factory is None:
            raise RuntimeError("未提供会话工厂：请传入 session 或在构造时给出 session_factory")
        async with self._session_factory() as owned, owned.begin():
            return await self._recover(owned, now=now)

    async def _recover(
        self,
        session: AsyncSession,
        *,
        now: datetime | None,
    ) -> list[ResumeReport]:
        service = ResumeService(session, clock=self._clock)
        return await service.reclaim_and_resume(now=now)


def build_resume_worker(
    session_factory: async_sessionmaker[AsyncSession],
) -> ResumeWorker:
    """装配一个续跑 worker（生产与测试共用同一套装配逻辑）。"""
    return ResumeWorker(session_factory)


__all__ = [
    "RESUMABLE_TASK_STATUSES",
    "TASK_STATUS_QUEUED",
    "ResumeReport",
    "ResumeService",
    "ResumeWorker",
    "build_resume_worker",
]
