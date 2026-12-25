"""Application lifespan owns the SAP connection pool."""

from __future__ import annotations

from app.core.config import AppSettings
from app.main import create_app
from app.sqlgw import executor


async def test_lifespan_initializes_and_closes_pool(semantic_dir) -> None:
    settings = AppSettings(
        _env_file=None,
        semantic_dir=semantic_dir,
        build_value_index=False,
        auth_mode="none",
    )
    app = create_app(settings)
    inner = app.app
    async with inner.router.lifespan_context(inner):
        assert executor._pool is not None
    assert executor._pool is None
