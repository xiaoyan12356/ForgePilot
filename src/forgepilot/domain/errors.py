"""领域层错误。

错误码与 design §3.1.7 的错误码表一一对应，便于接入层直接映射成 HTTP 响应。
"""

from __future__ import annotations

from typing import Any


class DomainError(Exception):
    """领域异常基类。"""

    error_code: str = "DOMAIN_ERROR"
    http_status: int = 400

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details: dict[str, Any] = details or {}

    def to_payload(self) -> dict[str, Any]:
        """转换成 design §3.1.6 的错误响应体。"""
        return {
            "error": {
                "code": self.error_code,
                "message": self.message,
                "details": self.details,
            }
        }


class InvalidCommandError(DomainError):
    """未知命令，或请求体含 ``target_status``（EDGE-26、D12）。"""

    error_code = "INVALID_COMMAND"
    http_status = 400


class TicketNotFoundError(DomainError):
    """工单不存在。"""

    error_code = "NOT_FOUND"
    http_status = 404


class TicketStateInvalidError(DomainError):
    """命令与当前状态不匹配 —— 转换表未命中（INV-1、AC-11）。

    ``details`` 至少包含 ``current_status`` 与 ``allowed_commands``，
    前端可据此直接禁用按钮（服务端仍会再校验一次）。
    """

    error_code = "TICKET_STATE_INVALID"
    http_status = 409


class TicketVersionConflictError(DomainError):
    """乐观锁冲突：工单已被并发修改（AC-02、AC-12）。

    错误码是 design §3.1.7 之外的补充，需回填该表。
    """

    error_code = "TICKET_VERSION_CONFLICT"
    http_status = 409
