"""SQL limiter should follow the settings passed to create_app."""

from __future__ import annotations

from app.core import concurrency
from app.core.config import AppSettings
from app.main import create_app


def test_create_app_initializes_sql_limiter_from_settings(semantic_dir) -> None:
    settings = AppSettings(
        _env_file=None,
        semantic_dir=semantic_dir,
        build_value_index=False,
        mssql_concurrency=1,
        max_concurrent_queries=5,
    )
    create_app(settings)
    assert concurrency._sql_limiter is not None
    assert concurrency._sql_limiter.total_tokens == 1
