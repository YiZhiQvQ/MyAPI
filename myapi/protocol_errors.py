"""Protocol-native error responses shared by relay handlers and middleware.

This module is intentionally independent from ``relay.py`` (it imports only
redaction, concurrency types and stdlib/FastAPI), so cross-cutting layers such
as the concurrency admission middleware never need relay's private helpers.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Dict, Optional

from fastapi.responses import JSONResponse

from .concurrency import ConcurrencyLimitExceeded
from .redaction import redact_text


def anthropic_error_type(status: int, explicit: Optional[str] = None) -> str:
    if explicit:
        return explicit
    if status == 400:
        return "invalid_request_error"
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 404:
        return "not_found_error"
    if status == 413:
        return "request_too_large"
    if status == 429:
        return "rate_limit_error"
    if status == 529:
        return "overloaded_error"
    if status >= 500:
        return "api_error"
    return "invalid_request_error"


def openai_error_type(status: int, explicit: Optional[str] = None) -> str:
    if explicit:
        return explicit
    if status == 400:
        return "invalid_request_error"
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 404:
        return "not_found_error"
    if status == 408:
        return "api_error"
    if status == 413:
        return "invalid_request_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


def error_response(
    protocol: str,
    status: int,
    message: str,
    code: Optional[str] = None,
    *,
    error_type: Optional[str] = None,
    request_id: Optional[str] = None,
    headers: Optional[Mapping[str, str]] = None,
) -> JSONResponse:
    """Build a protocol-native error JSON response."""
    try:
        status_code = int(status)
    except (TypeError, ValueError):
        status_code = 500
    if status_code < 400 or status_code > 599:
        status_code = 500
    # Defense in depth: never let key-shaped / header-echo content leave via an error.
    text = redact_text(message, None, 1000) or "请求失败"
    if protocol == "anthropic":
        err: Dict[str, Any] = {
            "type": anthropic_error_type(status_code, error_type),
            "message": text,
        }
        if code:
            err["code"] = redact_text(code, None, 100)
        content: Dict[str, Any] = {"type": "error", "error": err}
    else:
        err = {
            "message": text,
            "type": openai_error_type(status_code, error_type),
            "param": None,
            "code": redact_text(code, None, 100) if code else None,
        }
        content = {"error": err}
    response_headers: Dict[str, str] = {}
    if headers:
        for key, value in headers.items():
            if value is not None:
                response_headers[str(key)] = str(value)
    if request_id:
        response_headers["x-request-id"] = request_id
    return JSONResponse(status_code=status_code, content=content, headers=response_headers or None)


def budget_error_response(
    protocol: str, request_id: str, message: Optional[str] = None
) -> JSONResponse:
    text = message or "订阅额度已用尽，请等待额度重置或联系管理员"
    if protocol == "anthropic":
        return error_response(
            protocol, 429, text, "quota_exceeded",
            error_type="rate_limit_error", request_id=request_id,
        )
    return error_response(
        protocol, 429, text, "insufficient_quota",
        error_type="insufficient_quota", request_id=request_id,
    )


def budget_unavailable_response(
    protocol: str, request_id: str, code: str = "no_active_subscription"
) -> JSONResponse:
    """Non-admin employees need an active subscription with a positive budget.

    Reuses the budget-exhausted protocol shapes (HTTP 429, rate-limit/insufficient
    quota error type) with a distinct code so clients can tell "no usable budget"
    apart from "budget used up".
    """
    error_type = "rate_limit_error" if protocol == "anthropic" else "insufficient_quota"
    return error_response(
        protocol,
        429,
        "未配置有效订阅/预算，请联系管理员",
        code,
        error_type=error_type,
        request_id=request_id,
    )


def token_monthly_budget_error_response(
    protocol: str, request_id: str, message: Optional[str] = None
) -> JSONResponse:
    """429 for a token that reached its per-token monthly cap."""
    text = message or "该 API Key 的月度额度已用尽，请下月再试或联系管理员"
    error_type = "rate_limit_error" if protocol == "anthropic" else "insufficient_quota"
    return error_response(
        protocol,
        429,
        text,
        "token_monthly_budget_exhausted",
        error_type=error_type,
        request_id=request_id,
    )


def budget_rule_error_response(
    protocol: str,
    request_id: str,
    code: str = "member_budget_exhausted",
    message: Optional[str] = None,
) -> JSONResponse:
    """429 for a flexible member/global budget rule that ran out (v1.4.5).

    ``code`` is ``member_budget_exhausted`` or ``global_budget_exhausted`` so
    clients can tell a personal cap from the site-wide total cap.  Protocol
    shapes mirror the existing budget-exhausted responses (Anthropic
    rate_limit_error; OpenAI insufficient_quota).
    """
    error_type = "rate_limit_error" if protocol == "anthropic" else "insufficient_quota"
    if message is None:
        if code == "global_budget_exhausted":
            message = "全站总预算已用尽，请等待周期重置或联系管理员调整预算"
        else:
            message = "个人预算已用尽，请等待周期重置或联系管理员调整预算"
    return error_response(
        protocol, 429, message, code, error_type=error_type, request_id=request_id
    )


def concurrency_error_response(
    protocol: str, request_id: str, exc: ConcurrencyLimitExceeded
) -> JSONResponse:
    """Protocol-native 429 for a request that could not get a concurrency slot."""
    if exc.reason == "per_token":
        message = "当前 API Key 的并发请求已达上限（%d 路），请等待进行中的请求完成后再试" % (
            int(exc.limit) or 1
        )
    else:
        message = "当前服务繁忙（并发已达上限 %d 路），请稍后重试" % (int(exc.limit) or 1)
    if exc.waited_ms >= 1000:
        message += "（已排队 %.0f 秒）" % (exc.waited_ms / 1000.0)
    return error_response(
        protocol,
        429,
        message,
        "concurrency_limited",
        error_type="rate_limit_error",
        request_id=request_id,
        headers={"Retry-After": "2"},
    )


def maintenance_error_response(
    protocol: str, request_id: str, retry_after: int = 10
) -> JSONResponse:
    """Protocol-native 503 while a database maintenance job holds the relay gate.

    New relay requests wait in the handler for the (short) maintenance window to
    finish; only when it outlasts that wait do they get this retryable 503.
    """
    wait = max(1, int(retry_after or 10))
    message = "系统正在执行数据库维护，请约 %d 秒后重试" % wait
    return error_response(
        protocol,
        503,
        message,
        "maintenance_in_progress",
        error_type="overloaded_error" if protocol == "anthropic" else "server_error",
        request_id=request_id,
        headers={"Retry-After": str(wait)},
    )


__all__ = [
    "anthropic_error_type",
    "openai_error_type",
    "error_response",
    "budget_error_response",
    "budget_unavailable_response",
    "token_monthly_budget_error_response",
    "budget_rule_error_response",
    "concurrency_error_response",
    "maintenance_error_response",
]
