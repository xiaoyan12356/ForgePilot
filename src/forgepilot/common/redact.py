"""凭据脱敏。

日志与审计里不得出现明文凭据（design §5.2）。本模块是唯一的脱敏入口，
适配器层、审计日志、追踪都走这里，避免各处各写一套漏字段。
"""

from __future__ import annotations

from typing import Any

# 字段名大小写不敏感地匹配
SENSITIVE_KEYS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "authorization",
        "auth",
        "password",
        "passwd",
        "secret",
        "api_key",
        "apikey",
        "access_key",
        "secret_key",
        "cookie",
        "set-cookie",
        "session",
        "credential",
        "credentials",
        "private_key",
        "signature",
    }
)

REDACTED = "***"


def is_sensitive(key: str) -> bool:
    return key.strip().lower().replace("-", "_") in SENSITIVE_KEYS


def redact(value: Any, _depth: int = 0) -> Any:
    """递归脱敏任意结构中的敏感字段。

    只替换**键名命中**敏感清单的值；不猜测值本身的形态（如长得像 token 的
    普通字符串），避免误伤正常业务数据。
    """
    if _depth > 12:
        return value
    if isinstance(value, dict):
        return {
            key: (REDACTED if is_sensitive(str(key)) else redact(item, _depth + 1))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact(item, _depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(redact(item, _depth + 1) for item in value)
    return value
