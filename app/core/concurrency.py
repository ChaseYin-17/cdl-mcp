"""Blocking-call helpers: keep pyodbc work off the event loop."""

from __future__ import annotations

import functools
from typing import Any, TypeVar

import anyio
import anyio.to_thread

from app.core.config import get_settings

T = TypeVar("T")
_settings = get_settings()
sql_limiter: anyio.CapacityLimiter = anyio.CapacityLimiter(
    max(1, min(_settings.mssql_concurrency, _settings.max_concurrent_queries))
)


def init_thread_limiter(total: int = 40) -> None:
    anyio.to_thread.current_default_thread_limiter().total_tokens = total


async def run_blocking(func, /, *args: Any, **kwargs: Any) -> Any:
    return await anyio.to_thread.run_sync(functools.partial(func, *args, **kwargs))


async def run_sql_blocking(func, /, *args: Any, **kwargs: Any) -> Any:
    async with sql_limiter:
        return await anyio.to_thread.run_sync(functools.partial(func, *args, **kwargs))
