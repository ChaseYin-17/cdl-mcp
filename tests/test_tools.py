"""Production MCP run_sql tool behavior."""

from __future__ import annotations

from app import tools
from app.sqlgw.executor import ColumnMeta, QueryResult


async def test_run_sql_pushes_max_rows_into_guard_and_executor(
    settings, registry, monkeypatch
) -> None:
    seen: dict[str, object] = {}

    async def fake_execute_guarded(sql, *, settings, deadline=None):
        seen["sql"] = sql
        seen["max_rows"] = settings.mssql_max_rows
        return QueryResult(
            columns=[ColumnMeta("WO", "string")],
            rows=[["A"], ["B"]],
            total_rows=2,
            truncated=False,
            duration_ms=1,
        )

    monkeypatch.setattr(tools, "execute_guarded", fake_execute_guarded)
    outcome = await tools.run_sql(settings, sql="SELECT WO FROM DPS_WIP", max_rows=2)

    assert outcome.is_error is False
    assert "TOP 2" in str(seen["sql"])
    assert seen["max_rows"] == 2
    assert settings.mssql_max_rows == 5000
