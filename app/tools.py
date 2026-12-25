"""The four SAP data tools exposed over MCP (no evidence/session state)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from app.capabilities.base import ToolContext
from app.capabilities.sap.query import execute_guarded, guard_sql
from app.capabilities.sap.tools.schema_tools import (
    GetMetricTool,
    ResolveValuesTool,
    SearchSchemaTool,
)
from app.core.config import AppSettings
from app.core.errors import AppError, ErrorCode, GuardError
from app.core.logging import get_logger
from app.semantic.registry import SemanticRegistry

logger = get_logger(__name__)

_search_tool = SearchSchemaTool()
_metric_tool = GetMetricTool()
_resolve_tool = ResolveValuesTool()


@dataclass
class ToolOutcome:
    payload: dict[str, Any]
    is_error: bool = False


def _context(settings: AppSettings, registry: SemanticRegistry) -> ToolContext:
    return ToolContext(settings=settings, registry=registry)


def _outcome_from_payload(payload: dict[str, Any]) -> ToolOutcome:
    is_error = bool(payload.get("error") or payload.get("blocked"))
    return ToolOutcome(payload=payload, is_error=is_error)


async def search_schema(
    settings: AppSettings, registry: SemanticRegistry, query: str = "", limit: int | None = None
) -> ToolOutcome:
    ctx = _context(settings, registry)
    res = await _search_tool(ctx, {"query": query, "limit": limit})
    return _outcome_from_payload(res.payload)


async def get_metric(
    settings: AppSettings, registry: SemanticRegistry, names: list[str] | None = None
) -> ToolOutcome:
    ctx = _context(settings, registry)
    res = await _metric_tool(ctx, {"names": names or []})
    return _outcome_from_payload(res.payload)


async def resolve_values(
    settings: AppSettings, registry: SemanticRegistry, text: str = ""
) -> ToolOutcome:
    ctx = _context(settings, registry)
    res = await _resolve_tool(ctx, {"text": text})
    return _outcome_from_payload(res.payload)


def _bounded_rows(rows: list[list[Any]], max_bytes: int) -> tuple[list[list[Any]], bool]:
    """Keep the largest prefix of rows whose JSON encoding fits max_bytes."""
    if not rows:
        return rows, False
    raw = json.dumps(rows, ensure_ascii=False, default=str)
    if len(raw.encode("utf-8")) <= max_bytes:
        return rows, False
    lo, hi = 0, len(rows)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        size = len(json.dumps(rows[:mid], ensure_ascii=False, default=str).encode("utf-8"))
        if size <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return rows[:lo], True


async def run_sql(
    settings: AppSettings,
    *,
    sql: str,
    purpose: str = "",
    max_rows: int | None = None,
) -> ToolOutcome:
    sql = (sql or "").strip()
    if not sql:
        return ToolOutcome(
            {"error": ErrorCode.VALIDATION_ERROR.value, "message": "sql 不能为空"}, is_error=True
        )
    cap = settings.mssql_max_rows
    requested = cap
    if max_rows is not None:
        try:
            n = int(max_rows)
        except (TypeError, ValueError):
            return ToolOutcome(
                {"error": "INVALID_ARGS", "message": "max_rows 必须是整数"}, is_error=True
            )
        if n < 1:
            return ToolOutcome(
                {"error": "INVALID_ARGS", "message": "max_rows 必须 >= 1"}, is_error=True
            )
        requested = min(n, cap)
    run_settings = (
        settings
        if requested == cap
        else settings.model_copy(update={"mssql_max_rows": requested})
    )

    try:
        guarded = guard_sql(sql, settings=run_settings, question=purpose)
    except GuardError as exc:
        logger.info("sql_blocked", code=exc.code, sql=sql[:200])
        return ToolOutcome({**exc.to_tool_error(), "blocked": True}, is_error=True)
    except AppError as exc:
        return ToolOutcome({"error": exc.code.value, "message": exc.message}, is_error=True)

    try:
        result = await execute_guarded(guarded.sql, settings=run_settings)
    except AppError as exc:
        return ToolOutcome({"error": exc.code.value, "message": exc.message}, is_error=True)
    except Exception:  # noqa: BLE001
        logger.exception("run_sql_failed", purpose=purpose[:120])
        return ToolOutcome(
            {"error": ErrorCode.INTERNAL_ERROR.value, "message": "查询失败，请稍后重试"},
            is_error=True,
        )

    rows = result.rows
    truncated = result.truncated or len(rows) > requested
    if len(rows) > requested:
        rows = rows[:requested]
    rows, bytes_truncated = _bounded_rows(rows, settings.result_max_bytes)
    truncated = truncated or bytes_truncated

    payload: dict[str, Any] = {
        "columns": [{"name": c.name, "type": c.type} for c in result.columns],
        "rows": rows,
        "total_rows": result.total_rows,
        "returned_rows": len(rows),
        "truncated": truncated,
        "duration_ms": result.duration_ms,
    }
    if settings.include_executed_sql:
        payload["executed_sql"] = guarded.sql
    logger.info(
        "run_sql_ok",
        purpose=purpose[:120],
        returned_rows=len(rows),
        total_rows=result.total_rows,
        truncated=truncated,
        duration_ms=result.duration_ms,
    )
    return ToolOutcome(payload)
