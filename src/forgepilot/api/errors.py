"""统一错误响应（design §3.1.6）。

错误体**固定**为::

    {
      "error": {
        "code": "TICKET_STATE_INVALID",
        "message": "当前状态「分析中」不接受命令 merge",
        "details": {"current_status": "分析中"},
        "trace_id": "..."
      }
    }

FastAPI 默认的错误体是 ``{"detail": ...}`` —— 前端按 ``error.code`` 分支处理，
两套形状并存会让错误码丢失。因此这里把领域异常与 HTTP 异常都收敛成一种形状。
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from forgepilot.common.trace import current_trace_id
from forgepilot.domain.errors import DomainError

#: HTTP 状态码 → design §3.1.7 的错误码（没有更具体的码时用）
STATUS_CODES: dict[int, str] = {
    400: "INVALID_PARAM",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN_RESOURCE",
    404: "NOT_FOUND",
    409: "CONFLICT",
    422: "INVALID_PARAM",
    429: "RATE_LIMITED",
    503: "DEPENDENCY_UNAVAILABLE",
}


def error_body(
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """design §3.1.6 的错误体。"""
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details or {},
            "trace_id": current_trace_id(),
        }
    }


async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
    """领域异常 → design §3.1.6 的错误体（状态码取自异常本身）。"""
    return JSONResponse(
        status_code=exc.http_status,
        content=error_body(exc.error_code, exc.message, exc.details),
    )


async def http_error_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """HTTP 异常 → 同样的错误体。

    ``detail`` 是字典且带 ``code`` 时按结构化错误处理（接入层已经这么写的），
    否则按状态码映射到 design §3.1.7 的错误码。
    """
    # Starlette 把 detail 标注为 str | None，但接入层一直传结构化字典
    detail: Any = exc.detail
    if isinstance(detail, dict) and "code" in detail:
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(
                str(detail["code"]),
                str(detail.get("message", "")),
                detail.get("details") or {},
            ),
        )
    message = detail if isinstance(detail, str) else "请求失败"
    return JSONResponse(
        status_code=exc.status_code,
        content=error_body(STATUS_CODES.get(exc.status_code, "UNKNOWN"), message),
    )


async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """请求体校验失败 → ``400 INVALID_PARAM``（design §3.1.7 的码是 400）。"""
    return JSONResponse(
        status_code=400,
        content=error_body(
            "INVALID_PARAM",
            "请求参数校验失败",
            {"errors": [str(item.get("msg", "")) for item in exc.errors()]},
        ),
    )


def register_error_handlers(app: FastAPI) -> None:
    """注册统一错误处理。"""
    app.add_exception_handler(DomainError, domain_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(HTTPException, http_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_error_handler)  # type: ignore[arg-type]
