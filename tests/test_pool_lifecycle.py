"""Application lifespan owns the SAP connection pool."""

from __future__ import annotations

import threading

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


def test_pool_never_opens_more_than_max_connections() -> None:
    settings = AppSettings(_env_file=None, mssql_pool_max=1)
    pool = executor.MssqlPool(settings)
    created = []
    second_done = threading.Event()

    class FakeConn:
        def close(self):
            pass

    def fake_connect():
        conn = FakeConn()
        created.append(conn)
        return conn

    pool._connect = fake_connect

    def second_borrow():
        with pool.acquire():
            second_done.set()

    with pool.acquire():
        thread = threading.Thread(target=second_borrow)
        thread.start()
        assert not second_done.wait(0.2)
    thread.join(timeout=2)
    assert second_done.is_set()
    assert len(created) == 1
    pool.close_all()
