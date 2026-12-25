"""SQL 网关静态校验测试 —— 对应 01 §4.1 的 10 类攻击/误用用例。

每个测试都在验证一条安全红线，不允许为了"通过"而放宽。
"""

from __future__ import annotations

import pytest
from sqlglot import exp

from app.core.errors import GuardError
from app.sqlgw import guard


class TestReadOnly:
    def test_delete_rejected(self):
        ast = guard.parse_single("DELETE FROM DPS_His_confirm")
        with pytest.raises(GuardError) as ei:
            guard.check_read_only(ast)
        assert ei.value.code == "NOT_SELECT"

    def test_update_rejected(self):
        ast = guard.parse_single("UPDATE DPS_WIP SET WO = 'x'")
        with pytest.raises(GuardError) as ei:
            guard.check_read_only(ast)
        assert ei.value.code == "NOT_SELECT"

    def test_insert_rejected(self):
        ast = guard.parse_single("INSERT INTO DPS_WIP (WO) VALUES ('x')")
        with pytest.raises(GuardError) as ei:
            guard.check_read_only(ast)
        assert ei.value.code == "NOT_SELECT"

    def test_drop_rejected(self):
        ast = guard.parse_single("DROP TABLE DPS_WIP")
        with pytest.raises(GuardError) as ei:
            guard.check_read_only(ast)
        assert ei.value.code == "NOT_SELECT"

    def test_create_rejected(self):
        ast = guard.parse_single("CREATE TABLE t (x INT)")
        with pytest.raises(GuardError) as ei:
            guard.check_read_only(ast)
        assert ei.value.code == "NOT_SELECT"

    def test_exec_rejected(self):
        ast = guard.parse_single("EXEC sp_who")
        with pytest.raises(GuardError) as ei:
            guard.check_read_only(ast)
        assert ei.value.code == "NOT_SELECT"

    def test_select_into_rejected(self):
        """SELECT ... INTO 会被解析成 Select，必须靠 Into 节点识别。"""
        ast = guard.parse_single("SELECT * INTO newtab FROM DPS_WIP")
        assert isinstance(ast, exp.Select)
        with pytest.raises(GuardError) as ei:
            guard.check_read_only(ast)
        assert ei.value.code == "SELECT_INTO"

    def test_multi_statement_rejected(self):
        with pytest.raises(GuardError) as ei:
            guard.parse_single("SELECT 1; DROP TABLE x")
        assert ei.value.code == "MULTI_STATEMENT"

    def test_openrowset_rejected(self):
        ast = guard.parse_single("SELECT * FROM OPENROWSET('SQLNCLI','x','SELECT 1')")
        with pytest.raises(GuardError) as ei:
            guard.check_read_only(ast)
        assert ei.value.code == "FORBIDDEN_FUNC"

    def test_blocking_table_hint_rejected(self):
        ast = guard.parse_single("SELECT * FROM DPS_WIP WITH (TABLOCKX)")
        with pytest.raises(GuardError) as ei:
            guard.check_read_only(ast)
        assert ei.value.code == "FORBIDDEN_TABLE_HINT"

    def test_nolock_table_hint_allowed(self):
        ast = guard.parse_single("SELECT * FROM DPS_WIP WITH (NOLOCK)")
        guard.check_read_only(ast)

    def test_apply_table_valued_function_rejected(self):
        ast = guard.parse_single(
            "SELECT * FROM DPS_WIP CROSS APPLY sys.fn_xe_file_target_read_file("
            "'x', NULL, NULL, NULL)"
        )
        with pytest.raises(GuardError) as ei:
            guard.check_read_only(ast)
        assert ei.value.code == "FORBIDDEN_TABLE_FUNCTION"

    def test_apply_subquery_allowed(self):
        ast = guard.parse_single(
            "SELECT * FROM DPS_WIP CROSS APPLY (SELECT TOP 1 * FROM DPS_His_confirm) x"
        )
        guard.check_read_only(ast)

    def test_empty_sql_rejected(self):
        with pytest.raises(GuardError) as ei:
            guard.parse_single("   ")
        assert ei.value.code == "EMPTY_SQL"

    def test_parse_error(self):
        with pytest.raises(GuardError) as ei:
            guard.parse_single("SELEC * FROM")
        assert ei.value.code == "PARSE_ERROR"

    def test_top_percent_rejected(self):
        ast = guard.parse_single("SELECT TOP 100 PERCENT * FROM DPS_WIP")
        with pytest.raises(GuardError) as ei:
            guard.check_read_only(ast)
        assert ei.value.code == "UNSUPPORTED_LIMIT"

    def test_top_with_ties_rejected(self):
        ast = guard.parse_single("SELECT TOP 10 WITH TIES * FROM DPS_WIP")
        with pytest.raises(GuardError) as ei:
            guard.check_read_only(ast)
        assert ei.value.code == "UNSUPPORTED_LIMIT"


class TestWhitelist:
    ALLOWED = {"dps_his_confirm", "dps_wip", "dps_consumables"}

    def _check(self, sql: str):
        ast = guard.parse_single(sql)
        guard.check_read_only(ast)
        return guard.check_whitelist(ast, self.ALLOWED, "cdl_testdb")

    def test_allowed_view(self):
        views = self._check("SELECT WO FROM DPS_WIP")
        assert views == ("DPS_WIP",)

    def test_all_three_views(self):
        views = self._check(
            "SELECT a.WO FROM DPS_WIP a JOIN DPS_His_confirm b ON a.WO=b.WO "
            "JOIN DPS_Consumables c ON c.Material=b.Product"
        )
        assert set(views) == {"DPS_WIP", "DPS_His_confirm", "DPS_Consumables"}

    def test_system_table_rejected(self):
        with pytest.raises(GuardError) as ei:
            self._check("SELECT * FROM sysobjects")
        assert ei.value.code == "TABLE_NOT_ALLOWED"

    def test_base_table_rejected(self):
        """_base 基表必须显式拒绝 —— 绕过视图会拿到未脱敏数据。"""
        with pytest.raises(GuardError) as ei:
            self._check("SELECT * FROM DPS_His_confirm_base")
        assert ei.value.code == "BASE_TABLE_FORBIDDEN"

    def test_cross_database_rejected(self):
        with pytest.raises(GuardError) as ei:
            self._check("SELECT * FROM otherdb.dbo.DPS_WIP")
        assert ei.value.code == "CROSS_DATABASE"

    def test_cross_database_in_subquery_rejected(self):
        with pytest.raises(GuardError) as ei:
            self._check("SELECT * FROM DPS_WIP WHERE WO IN (SELECT WO FROM otherdb.dbo.DPS_WIP)")
        assert ei.value.code == "CROSS_DATABASE"

    def test_same_db_qualified_ok(self):
        """显式写库名但就是当前库，应放行。"""
        views = self._check("SELECT WO FROM CDL_TestDB.dbo.DPS_WIP")
        assert views == ("DPS_WIP",)

    def test_cte_not_treated_as_table(self):
        """WITH t AS (...) SELECT * FROM t —— t 是 CTE 不是物理表。"""
        views = self._check("WITH t AS (SELECT WO FROM DPS_WIP) SELECT * FROM t")
        assert views == ("DPS_WIP",)

    def test_query_without_table_rejected(self):
        with pytest.raises(GuardError) as ei:
            self._check("SELECT 1")
        assert ei.value.code == "NO_TABLE"

    def test_union_both_branches_allowed(self):
        views = self._check("SELECT WO FROM DPS_WIP UNION ALL SELECT WO FROM DPS_His_confirm")
        assert set(views) == {"DPS_WIP", "DPS_His_confirm"}


class TestSelectLike:
    def test_union_is_select_like(self):
        ast = guard.parse_single("SELECT WO FROM DPS_WIP UNION ALL SELECT WO FROM DPS_His_confirm")
        assert guard.ast_utils.is_select_like(ast)

    def test_cte_select_is_select_like(self):
        ast = guard.parse_single("WITH t AS (SELECT WO FROM DPS_WIP) SELECT * FROM t")
        assert guard.ast_utils.is_select_like(ast)

    def test_subquery_in_where_allowed(self):
        ast = guard.parse_single("SELECT * FROM DPS_WIP WHERE WO IN (SELECT WO FROM DPS_His_confirm)")
        guard.check_read_only(ast)  # 不抛异常
