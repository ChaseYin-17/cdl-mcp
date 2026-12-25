"""统一错误码与异常（03 §1）。

对外只暴露 code + message + trace_id，绝不返回堆栈。
"""

from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    VALIDATION_ERROR = "VALIDATION_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    SQL_BLOCKED = "SQL_BLOCKED"
    SQL_TIMEOUT = "SQL_TIMEOUT"
    SQL_ERROR = "SQL_ERROR"


# HTTP 状态码映射
_HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.VALIDATION_ERROR: 422,
    ErrorCode.SQL_TIMEOUT: 504,
}

_RETRYABLE: frozenset[ErrorCode] = frozenset({ErrorCode.SQL_ERROR, ErrorCode.VALIDATION_ERROR})
_NOT_RETRYABLE: frozenset[ErrorCode] = frozenset(
    {
        ErrorCode.SQL_TIMEOUT,
        ErrorCode.SQL_BLOCKED,
        ErrorCode.BUDGET_EXCEEDED,
        ErrorCode.INTERNAL_ERROR,
    }
)


class AppError(Exception):
    """业务异常。所有对外错误都应使用它。"""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        http_status: int | None = None,
        detail: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status if http_status is not None else _HTTP_STATUS.get(code, 400)
        self.detail = detail or {}

    @property
    def retryable(self) -> bool:
        """修 SQL 再试一次能不能解决。未知错误保守地当作可重试。"""
        return self.code not in _NOT_RETRYABLE


class GuardError(Exception):
    """SQL 网关的静态校验失败。

    注意：这不是 AppError —— 它不直接暴露给用户，而是转换成
    run_sql 工具的结构化错误返回给模型，让模型有机会自行修正。
    """

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def to_tool_error(self) -> dict:
        return {
            "error": self.code,
            "message": self.message,
            "hint": self.hint or "请修正 SQL 后重试",
        }
