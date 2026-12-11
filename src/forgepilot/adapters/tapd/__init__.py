"""TAPD 适配器包：客户端 + 状态映射表。"""

from forgepilot.adapters.tapd.client import TapdAdapter
from forgepilot.adapters.tapd.mapping import (
    KNOWN_TAPD_STATUSES,
    LOCAL_TO_TAPD_WHITELIST,
    MappingResult,
    can_write_back,
    map_tapd_status,
    tapd_value_for,
)

__all__ = [
    "KNOWN_TAPD_STATUSES",
    "LOCAL_TO_TAPD_WHITELIST",
    "MappingResult",
    "TapdAdapter",
    "can_write_back",
    "map_tapd_status",
    "tapd_value_for",
]
