"""结构化日志（design §7.1）。

统一字段（design §7.1）：``ts / level / trace_id / ticket_no / round / task_id /
module / event / error_code``。

**正文不入日志**：工单正文、评论、附件只记 ID 与摘要（design §5.4）。
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

#: 统一字段集（design §7.1）
LOG_FIELDS = (
    "ts",
    "level",
    "trace_id",
    "ticket_no",
    "round",
    "task_id",
    "module",
    "event",
    "error_code",
)


class JsonFormatter(logging.Formatter):
    """把日志记录格式化成一行 JSON。

    输出字段**固定为** design §7.1 的九个 —— 不多不少，因此每行日志的
    schema 一致、可被同一套查询消费。附加信息走 ``event`` / ``error_code``
    或告警回调，不塞进日志行。
    """

    def format(self, record: logging.LogRecord) -> str:
        from forgepilot.common.trace import current_request_id

        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "trace_id": getattr(record, "trace_id", None) or current_request_id(),
            "ticket_no": getattr(record, "ticket_no", None),
            "round": getattr(record, "round", None),
            "task_id": getattr(record, "task_id", None),
            # 「module」是 stdlib logging 的保留属性（调用点模块名），
            # 因此内部用 fp_module 承载，输出时仍映射为 design §7.1 的 module
            "module": getattr(record, "fp_module", None),
            "event": getattr(record, "event", None) or record.getMessage(),
            "error_code": getattr(record, "error_code", None),
        }
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: int = logging.INFO) -> None:
    """把根 logger 配成结构化 JSON 输出。"""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)


def log_event(
    logger: logging.Logger,
    event: str,
    *,
    level: int = logging.INFO,
    ticket_no: str | None = None,
    round_no: int | None = None,
    task_id: str | None = None,
    module: str | None = None,
    error_code: str | None = None,
    **extra: Any,
) -> None:
    """记一条结构化事件（只允许固定字段 + 摘要）。"""
    logger.log(
        level,
        event,
        extra={
            "event": event,
            "ticket_no": ticket_no,
            "round": round_no,
            "task_id": task_id,
            "fp_module": module,
            "error_code": error_code,
            **extra,
        },
    )
