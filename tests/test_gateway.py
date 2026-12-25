"""SQL gateway tests for the standalone service."""

from __future__ import annotations

import pytest

from app.core.errors import GuardError
from app.sqlgw.gateway import build_guarded_sql


class TestBuildGuardedSql:
    def test_normal_select_allowed_without_scope(self, settings):
        guarded = build_guarded_sql(
            "SELECT Cell, COUNT(*) y FROM DPS_His_confirm GROUP BY Cell",
            settings=settings,
        )
        sql = guarded.sql.lower()
        assert "top" in sql
        assert "dps_his_confirm" in sql
        # no row-level predicate injected (row_scope off)
        assert "cell in" not in sql
        assert "plant in" not in sql

    def test_whitelist_enforced(self, settings):
        with pytest.raises(GuardError):
            build_guarded_sql("SELECT * FROM dbo.OtherTable", settings=settings)

    def test_base_table_blocked(self, settings):
        with pytest.raises(GuardError):
            build_guarded_sql(
                "SELECT * FROM DPS_His_confirm_base", settings=settings
            )

    def test_cte_base_table_blocked(self, settings):
        with pytest.raises(GuardError):
            build_guarded_sql(
                "WITH x AS (SELECT 1 AS a) SELECT * FROM x", settings=settings
            )
        with pytest.raises(GuardError):
            build_guarded_sql(
                "WITH DPS_His_confirm_base AS (SELECT 1 AS x) SELECT * FROM DPS_His_confirm_base",
                settings=settings,
            )

    def test_dangerous_sql_blocked(self, settings):
        for sql in (
            "DELETE FROM DPS_WIP",
            "DROP TABLE DPS_WIP",
            "SELECT * INTO #x FROM DPS_WIP",
            "SELECT * FROM DPS_WIP; SELECT 1",
            "EXEC sp_who",
        ):
            with pytest.raises(GuardError):
                build_guarded_sql(sql, settings=settings)

    def test_top_clamped(self, settings):
        guarded = build_guarded_sql(
            "SELECT TOP 99999 WO FROM DPS_WIP", settings=settings
        )
        assert str(settings.mssql_max_rows) in guarded.sql
