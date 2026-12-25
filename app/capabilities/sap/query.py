"""Guarded SAP query helpers used by the standalone MCP service."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from app.core.concurrency import run_sql_blocking
from app.core.config import AppSettings
from app.core.errors import AppError, ErrorCode
from app.core.logging import get_logger
from app.sqlgw import executor
from app.sqlgw.executor import QueryResult
from app.sqlgw.gateway import build_guarded_sql, check_syntax_only

logger = get_logger(__name__)


@dataclass(frozen=True)
class ExecutedQuery:
    guarded_sql: str
    result: QueryResult
    referenced_views: tuple[str, ...]


def validate_user_sql(sql: str, *, settings: AppSettings) -> None:
    check_syntax_only(sql, settings=settings)


def guard_sql(
    sql: str,
    *,
    settings: AppSettings,
    question: str = "",
) -> Any:
    """Validate and rewrite SQL."""
    return build_guarded_sql(sql, settings=settings, question=question)


def _effective_settings(settings: AppSettings, deadline: float | None) -> AppSettings:
    if deadline is None:
        return settings
    remaining = deadline - time.monotonic()
    if remaining <= 1.0:
        raise AppError(ErrorCode.BUDGET_EXCEEDED, "剩余处理时间不足，已停止发起新的查询")
    configured = int(settings.mssql_query_timeout_s)
    effective = max(1, min(configured, int(remaining)))
    if effective >= configured:
        return settings
    return settings.model_copy(update={"mssql_query_timeout_s": effective})


async def execute_guarded(
    guarded_sql: str,
    *,
    settings: AppSettings,
    deadline: float | None = None,
) -> QueryResult:
    run_settings = _effective_settings(settings, deadline)
    return await run_sql_blocking(executor.execute, guarded_sql, settings=run_settings)


async def run_guarded(
    sql: str,
    *,
    settings: AppSettings,
    question: str = "",
    deadline: float | None = None,
) -> ExecutedQuery:
    guarded = guard_sql(sql, settings=settings, question=question)
    result = await execute_guarded(guarded.sql, settings=settings, deadline=deadline)
    return ExecutedQuery(
        guarded_sql=guarded.sql,
        result=result,
        referenced_views=guarded.referenced_views,
    )


def _probe_sync(settings: AppSettings) -> bool:
    executor.execute("SELECT 1 AS ok", settings=settings, preview_rows=1)
    return True


async def probe_connection(settings: AppSettings) -> tuple[bool, int]:
    started = time.monotonic()
    try:
        await run_sql_blocking(_probe_sync, settings)
        return True, int((time.monotonic() - started) * 1000)
    except Exception:  # noqa: BLE001
        return False, int((time.monotonic() - started) * 1000)


def _sample_enums_sync(
    settings: AppSettings, enum_specs: list[tuple[str, str, int]]
) -> dict[tuple[str, str], list[str]]:
    out: dict[tuple[str, str], list[str]] = {}
    for view, column, _limit in enum_specs:
        try:
            result = executor.execute(
                f"SELECT DISTINCT TOP 200 [{column}] AS v FROM {view} "
                f"WHERE [{column}] IS NOT NULL AND LTRIM(RTRIM([{column}])) <> ''",
                settings=settings,
                preview_rows=200,
            )
            out[(view, column)] = [str(r[0]) for r in result.rows if r[0] is not None]
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "value_sample_failed", view=view, column=column, error=str(exc)[:120]
            )
    return out


async def sample_enum_values(
    settings: AppSettings, enum_specs: list[tuple[str, str, int]]
) -> dict[tuple[str, str], list[str]]:
    return await run_sql_blocking(_sample_enums_sync, settings, enum_specs)
