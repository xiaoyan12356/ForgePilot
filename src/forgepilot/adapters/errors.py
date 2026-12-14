"""适配器层错误分类与错误码。

对应 design §8.1 的七类错误。分类决定**能不能重试**、**要不要熔断**、
**降级成什么**，因此必须落在类型上而不是靠调用方判断异常文本。
"""

from __future__ import annotations

from enum import StrEnum


class ErrorClass(StrEnum):
    """design §8.1 的错误分类。"""

    E1_TRANSIENT = "E1"
    E2_DEPENDENCY_UNAVAILABLE = "E2"
    E3_BAD_DATA = "E3"
    E4_STATE_CONFLICT = "E4"
    E5_PERMISSION = "E5"
    E6_UNRECOVERABLE = "E6"
    E7_EXTERNAL_CONFLICT = "E7"


class AdapterError(Exception):
    """适配器异常基类。"""

    error_class: ErrorClass = ErrorClass.E1_TRANSIENT
    error_code: str = "ADAPTER_ERROR"
    retryable: bool = True

    def __init__(self, message: str, *, adapter: str = "", detail: dict[str, object] | None = None):
        super().__init__(message)
        self.adapter = adapter
        self.detail = detail or {}


class TransientError(AdapterError):
    """E1 瞬时：网络抖动、超时、限流、503。可指数退避重试。"""

    error_class = ErrorClass.E1_TRANSIENT
    error_code = "DEPENDENCY_TIMEOUT"


class DependencyUnavailableError(AdapterError):
    """E2 依赖不可用：熔断打开、依赖持续失败。可有上限地重试。"""

    error_class = ErrorClass.E2_DEPENDENCY_UNAVAILABLE
    error_code = "DEPENDENCY_UNAVAILABLE"


class BadDataError(AdapterError):
    """E3 数据坏：返回内容不合法。丢弃本次输出后重试。"""

    error_class = ErrorClass.E3_BAD_DATA
    error_code = "DEPENDENCY_BAD_DATA"


class StateConflictError(AdapterError):
    """E4 状态冲突：与当前状态冲突。**不重试**。"""

    error_class = ErrorClass.E4_STATE_CONFLICT
    error_code = "DEPENDENCY_STATE_CONFLICT"
    retryable = False


class PermissionDeniedError(AdapterError):
    """E5 权限：凭据无权访问。**不重试**。"""

    error_class = ErrorClass.E5_PERMISSION
    error_code = "DEPENDENCY_PERMISSION_DENIED"
    retryable = False


class UnrecoverableError(AdapterError):
    """E6 不可恢复：宿主反复崩溃、模型持续不可用、任务超时。**不重试**。"""

    error_class = ErrorClass.E6_UNRECOVERABLE
    error_code = "DEPENDENCY_UNRECOVERABLE"
    retryable = False


class ExternalConflictError(AdapterError):
    """E7 外部冲突：分支被推进、PR 已被外部合入。**不重试**，需人处理。"""

    error_class = ErrorClass.E7_EXTERNAL_CONFLICT
    error_code = "DEPENDENCY_EXTERNAL_CONFLICT"
    retryable = False


#: 各错误分类是否可重试（design §8.3：E4/E5/E7 一律不重试）
RETRYABLE_CLASSES = frozenset(
    {
        ErrorClass.E1_TRANSIENT,
        ErrorClass.E2_DEPENDENCY_UNAVAILABLE,
        ErrorClass.E3_BAD_DATA,
    }
)
