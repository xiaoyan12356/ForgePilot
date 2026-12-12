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


class ForbiddenNotOwnerError(DomainError):
    """非模块 owner 试图合入 / 返修（design §3.1.7 ``FORBIDDEN_NOT_OWNER``）。"""

    error_code = "FORBIDDEN_NOT_OWNER"
    http_status = 403


class TaskAlreadyRunningError(DomainError):
    """该单已有在途任务（design §3.1.7 ``TASK_ALREADY_RUNNING``、EDGE-08）。

    工单级互斥：同一张单同时最多一个在途任务。
    """

    error_code = "TASK_ALREADY_RUNNING"
    http_status = 409


class ReviewOpinionRequiredError(DomainError):
    """返修前必须先有评审意见（design §3.2.2）。

    意见必须**先**落库，命令只引用已存在的意见 —— 保证「已关联的意见」与
    闸门校验读的是同一份数据（AC-11①）。

    错误码是 design §3.1.7 之外的补充，需回填该表。
    """

    error_code = "REVIEW_OPINION_REQUIRED"
    http_status = 422


class MergeGateError(DomainError):
    """合入闸门拒绝（design §3.2.3 的 5 条拒绝）。

    错误码由调用方给出：``PENDING_REVIEW_OPINIONS`` / ``VERIFICATION_NOT_PASSED`` /
    ``PR_NOT_MERGEABLE``。
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        http_status: int = 409,
    ) -> None:
        super().__init__(message, details=details)
        self.error_code = code
        self.http_status = http_status


class PrNotFoundError(DomainError):
    """PR 不存在。

    错误码是 design §3.1.7 之外的补充，需回填该表（与 D-2 / D-12 同性质）。
    """

    error_code = "PR_NOT_FOUND"
    http_status = 404


class MergeStateError(DomainError):
    """合入子状态机的非法流转。

    错误码是 design §3.1.7 之外的补充，需回填该表（与 D-2 / D-12 同性质）。
    """

    error_code = "INVALID_MERGE_STATE"
    http_status = 409
