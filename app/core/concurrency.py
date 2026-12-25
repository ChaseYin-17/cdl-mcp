"""Blocking-call helpers: keep pyodbc work off the event loop."""

from __future__ import annotations

import functools
from typing import Any, TypeVar

import anyio
import anyio.to_thread

from app.core.config import AppSettings, get_settings

T = TypeVar("T")
_sql_limiter: anyio.CapacityLimiter | None = None


def init_sql_limiter(settings: AppSettings | None = None) -> None:
    global _sql_limiter
    settings = settings or get_settings()
    _sql_limiter = anyio.CapacityLimiter(
        max(1, min(settings.mssql_concurrency, settings.max_concurrent_queries))
    )


def _get_sql_limiter() -> anyio.CapacityLimiter:
    global _sql_limiter
    if _sql_limiter is None:
        init_sql_limiter()
    return _sql_limiter


def init_thread_limiter(total: int = 40) -> None:
    anyio.to_thread.current_default_thread_limiter().total_tokens = total


async def run_blocking(func, /, *args: Any, **kwargs: Any) -> Any:
    return await anyio.to_thread.run_sync(functools.partial(func, *args, **kwargs))


async def run_sql_blocking(func, /, *args: Any, **kwargs: Any) -> Any:
    async with _get_sql_limiter():
        return await anyio.to_thread.run_sync(functools.partial(func, *args, **kwargs))
