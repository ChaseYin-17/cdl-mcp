"""查询超时必须真的设到连接上。

回归点：``cursor.timeout`` 在 pyodbc 5.x 上不存在，原实现用
``contextlib.suppress(Exception)`` 把它吞掉，于是慢查询没有上限，
一个查询就能吃光 Agent 的整轮预算（60s），模型拿不到可重试的报错。
"""

from __future__ import annotations

from app.core.config import AppSettings
from app.sqlgw import executor


class _FakeCursor:
    description = [("col", int)]

    def execute(self, sql, *params):  # noqa: D102
        self.sql = sql

    def __iter__(self):
        return iter([])


class _FakeConn:
    def __init__(self):
        self.timeout = -1
        self.cursor_obj = _FakeCursor()

    def cursor(self):
        return self.cursor_obj


class _FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        conn = self._conn

        class _Ctx:
            def __enter__(self):
                return conn

            def __exit__(self, *exc):
                return False

        return _Ctx()


def test_query_timeout_is_set_on_connection(monkeypatch):
    settings = AppSettings(_env_file=None, mssql_query_timeout_s=15)
    conn = _FakeConn()
    monkeypatch.setattr(executor, "_get_pool", lambda _s: _FakePool(conn))

    result = executor.execute("SELECT 1", settings=settings)

    assert conn.timeout == 15, "超时必须设在连接上，否则 pyodbc 会拒绝"
    assert result.total_rows == 0


def test_default_fetch_returns_full_rows_not_agent_preview(monkeypatch):
    """执行器默认取全量（上限 mssql_max_rows），预览裁剪由调用方负责。"""

    class _ManyRowsCursor(_FakeCursor):
        def __iter__(self):
            return iter([(i,) for i in range(40)])

    class _ManyConn(_FakeConn):
        def __init__(self):
            super().__init__()
            self.cursor_obj = _ManyRowsCursor()

    settings = AppSettings(
        _env_file=None,
        mssql_query_timeout_s=15,
        mssql_max_rows=5000,
    )
    monkeypatch.setattr(executor, "_get_pool", lambda _s: _FakePool(_ManyConn()))

    full = executor.execute("SELECT 1", settings=settings)
    assert len(full.rows) == 40
    assert full.total_rows == 40

    limited = executor.execute("SELECT 1", settings=settings, preview_rows=5)
    assert len(limited.rows) == 5


def test_unsettable_timeout_is_logged_not_swallowed(monkeypatch):
    """驱动不支持设超时时必须留痕：静默吞掉正是上一个 bug 的成因。"""

    class _StubbornConn:
        @property
        def timeout(self):  # noqa: D102
            return -1

        @timeout.setter
        def timeout(self, _value):
            raise AttributeError("cursor/connection attribute not settable")

        def cursor(self):
            return _FakeCursor()

    settings = AppSettings(_env_file=None, mssql_query_timeout_s=15)
    monkeypatch.setattr(executor, "_get_pool", lambda _s: _FakePool(_StubbornConn()))

    from structlog.testing import capture_logs

    with capture_logs() as logs:
        executor.execute("SELECT 1", settings=settings)

    assert any(e.get("event") == "query_timeout_unavailable" for e in logs)
