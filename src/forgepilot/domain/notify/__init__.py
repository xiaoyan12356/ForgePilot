"""通知领域层（M8）：分级规则、用户可见文案、站内消息查询。

三层职责分工：

- :mod:`forgepilot.domain.notify.rules` —— **纯规则**：告警分级（P0~P3）、
  文案生成（区分「系统原因」与「信息不足」）、内部信息脱敏。
- :mod:`forgepilot.domain.notify.queries` —— **读模型**：站内消息列表与未读数。

规则层不碰数据库、不碰 IO —— 因此可以被 worker、接口层、巡检脚本共用，
也便于用纯函数单测覆盖。
"""

from forgepilot.domain.notify.queries import (
    NotificationPage,
    NotificationRecord,
    list_notifications,
    unread_count,
)
from forgepilot.domain.notify.rules import (
    ALERT_LEVELS,
    AlertLevel,
    NotificationRule,
    classify_event,
    redact_internal,
)

__all__ = [
    "ALERT_LEVELS",
    "AlertLevel",
    "NotificationPage",
    "NotificationRecord",
    "NotificationRule",
    "classify_event",
    "list_notifications",
    "redact_internal",
    "unread_count",
]
