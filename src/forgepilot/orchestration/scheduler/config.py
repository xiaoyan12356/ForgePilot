"""调度参数（design §6.3 容量模型、§5.3 执行安全、ADR-006）。

**所有阈值集中在这一个 dataclass 里**，不散落到业务代码中当魔法数字。
理由有三：

1. **口径唯一**：并发上限 8、时间窗 09:00–20:00、租约时长、超时 30min
   在 design 里各出现一次；散落会让「改一处漏一处」变成常态。
2. **可测试**：测试注入一份改小的时间窗/租约即可确定性地触发边界，
   不必真的等 30 分钟。
3. **可运维**：部署方按集群规模调整并发与租约时，改一处配置即可，
   不用改业务逻辑。

时区口径：**窗口按 Asia/Shanghai 判定，库里一律存 UTC**（design §3.1.3）。
两者之间的换算集中在本模块，避免各处自己算本地小时。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

#: 自动修复的时间窗所在时区（design Task 18 验收：09:00–20:00 Asia/Shanghai）
SCHEDULER_TIMEZONE = ZoneInfo("Asia/Shanghai")


class Clock(Protocol):
    """时钟 —— 注入以便测试确定性地驱动租约到期与时间窗判定。"""

    def __call__(self) -> datetime:
        """返回当前时刻（UTC，带时区）。"""
        ...


@dataclass(frozen=True)
class SchedulerConfig:
    """调度器的运行参数。

    全部带默认值 —— 默认值即 design §6.3 与 §5.3 规定的基线值，
    部署方不需要为「跑起来」做任何配置。
    """

    #: 修复并发上限（design §6.3「修复并发 ≤ 8」）。超出部分保持「排队中」。
    max_concurrent_repairs: int = 8

    #: 单轮抢占的任务条数。
    #:
    #: 取值**大于**并发上限是刻意的：一轮里抢到的任务先按并发上限派发，
    #: 剩下的继续排队。若抢的条数等于并发上限，队列积压时调度器每轮只能
    #: 多消化并发上限那么多 —— 积压永远追不上。
    claim_batch_size: int = 32

    #: 修复任务队列深度上限（design §6.3「队列深度 ≤ 200」）。
    #: 达到上限时新任务**保持排队、不丢弃**（EDGE-20）。
    max_queue_depth: int = 200

    #: 抢占租约时长（秒）。宿主进程被 kill -9 后，租约到期即被回收。
    lease_seconds: int = 120

    #: 任务墙钟超时（秒）—— design §5.3「墙钟超时（默认 30min）」
    default_timeout_seconds: int = 30 * 60

    #: Agent Loop 步数上限 —— design §5.3「步数上限」。
    #: 达到上限即熔断，任务不再无限占用执行机。
    max_steps: int = 40

    #: 自动修复时间窗的起点（本地时间，Asia/Shanghai）
    auto_fix_window_start: time = time(9, 0)

    #: 自动修复时间窗的终点（本地时间，Asia/Shanghai）
    auto_fix_window_end: time = time(20, 0)

    #: 调度决策延迟预算（秒）—— design §6.5「轮询延迟 P95 < 5s」
    dispatch_latency_budget_seconds: float = 5.0

    #: 调度器轮询间隔（秒）。取 1s 是为了让「任务就绪 → 分配执行环境」
    #: 的延迟稳定落在 5s 预算之内。
    poll_interval_seconds: float = 1.0

    @property
    def lease_duration(self) -> timedelta:
        """租约时长（timedelta 形式）。"""
        return timedelta(seconds=self.lease_seconds)

    @property
    def default_timeout(self) -> timedelta:
        """墙钟超时（timedelta 形式）。"""
        return timedelta(seconds=self.default_timeout_seconds)

    def in_auto_fix_window(self, moment: datetime) -> bool:
        """该时刻是否落在自动修复时间窗内。

        **存的是 UTC，判定用本地时区**（Asia/Shanghai）—— 时间窗是给人看的
        「白天干活」，不是给数据库看的绝对时刻。

        跨零点的窗口（起点晚于终点）也支持：此时判定为「不在窗口内」，
        因为本系统的窗口是「早上开工、晚上收工」这种不跨零点的形态，
        跨零点会让「窗口外排队」的语义变得难以解释。
        """
        local = moment.astimezone(SCHEDULER_TIMEZONE)
        return self.auto_fix_window_start <= local.time() < self.auto_fix_window_end

    def utc_now(self) -> datetime:
        """当前时刻（UTC，带时区）。

        刻意做成方法而不是直接用 :func:`datetime.now` —— 测试注入假时钟后，
        全部时间判定都会跟着走。
        """
        return datetime.now(UTC)


__all__ = ["SCHEDULER_TIMEZONE", "SchedulerConfig"]
