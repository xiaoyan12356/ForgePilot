"""执行环境：注册、分配与不可用降级（design §4.2.10 / §6.4 / Task 19）。

- :mod:`forgepilot.orchestration.env.registry` —— 环境注册表（心跳、单设备授权）
- :mod:`forgepilot.orchestration.env.allocator` —— 按容量分配环境
"""

from forgepilot.orchestration.env.allocator import (
    AllocationResult,
    EnvAllocator,
)
from forgepilot.orchestration.env.registry import (
    EnvRecord,
    EnvRegistry,
    RegistrationRejectedError,
)

__all__ = [
    "AllocationResult",
    "EnvAllocator",
    "EnvRecord",
    "EnvRegistry",
    "RegistrationRejectedError",
]
