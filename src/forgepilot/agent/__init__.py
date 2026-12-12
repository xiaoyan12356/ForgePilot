"""M9：对话编排层（design §1.2.1 两条入口路径 / §1.4.5 对话链路）。

**M9 的三条不做**（R5）：不做初筛（→ M3）、不分配执行环境（→ M4）、不改代码
（→ M5）。它只做定位、确认、委派、跟踪、回灌。
"""

from forgepilot.agent.locator import LocationResult, TicketLocator, TicketRef
from forgepilot.agent.planner import AgentReply, IntentClassifier, IntentPlanner
from forgepilot.agent.session import (
    ROLE_AGENT,
    ROLE_USER,
    AgentMessage,
    AgentSessionRecord,
    SessionService,
)

__all__ = [
    "ROLE_AGENT",
    "ROLE_USER",
    "AgentMessage",
    "AgentReply",
    "AgentSessionRecord",
    "IntentClassifier",
    "IntentPlanner",
    "LocationResult",
    "SessionService",
    "TicketLocator",
    "TicketRef",
]
