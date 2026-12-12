"""任务队列与抢占式调度器（design ADR-006 / §6.3 / Task 18）。

``tasks`` 表即队列（ADR-006）。本包提供队列的**领域逻辑**：

- :mod:`forgepilot.orchestration.scheduler.config` —— 调度参数（并发上限、
  自动修复时间窗、租约时长、队列深度上限）
- :mod:`forgepilot.orchestration.scheduler.queue` —— 抢占、回收、派发
- :mod:`forgepilot.orchestration.scheduler.timeout` —— 超时熔断与步数上限

调度 worker（常驻进程）住在 :mod:`forgepilot.workers.scheduler`。
"""

from forgepilot.orchestration.scheduler.config import SchedulerConfig
from forgepilot.orchestration.scheduler.queue import (
    ClaimedTask,
    DispatchReport,
    TaskQueue,
)

__all__ = [
    "ClaimedTask",
    "DispatchReport",
    "SchedulerConfig",
    "TaskQueue",
]
