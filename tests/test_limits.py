"""行数上限注入测试（01 §4.3）。

T-SQL 的 1033 陷阱：派生表内不能有 ORDER BY，必须分情况处理。
"""

from __future__ import annotations

import sqlglot

from app.sqlgw.limits import enforce_top


def _apply(sql: str, max_rows: int = 5000) -> str:
    ast = sqlglot.parse_one(sql, read="tsql")
    out = enforce_top(ast, max_rows)
    return out.sql(dialect="tsql")


class TestSimpleSelect:
    def test_adds_top(self):
        assert "TOP 5000" in _apply("SELECT * FROM DPS_WIP")

    def test_keeps_smaller_top(self):
        assert "TOP 10" in _apply("SELECT TOP 10 * FROM DPS_WIP")

    def test_reduces_larger_top(self):
        assert "TOP 5000" in _apply("SELECT TOP 999999 * FROM DPS_WIP")

    def test_with_order_by(self):
        out = _apply("SELECT * FROM DPS_WIP ORDER BY WO")
        assert "TOP 5000" in out and "ORDER BY" in out

    def test_syntax_valid_with_order_by(self):
        """加 TOP 后必须能被重新解析（验证不是靠字符串拼接）。"""
        sql = _apply("SELECT * FROM DPS_WIP ORDER BY WO")
        sqlglot.parse_one(sql, read="tsql")

    def test_aggregate_query(self):
        out = _apply("SELECT Cell, COUNT(*) FROM DPS_His_confirm GROUP BY Cell")
        assert "TOP 5000" in out

    def test_top_percent_replaced_with_plain_top(self):
        out = _apply("SELECT TOP 10 PERCENT * FROM DPS_WIP")
        assert "TOP 5000" in out
        assert "PERCENT" not in out

    def test_top_with_ties_replaced_with_plain_top(self):
        out = _apply("SELECT TOP 10 WITH TIES * FROM DPS_WIP")
        assert "TOP 5000" in out
        assert "TIES" not in out

    def test_offset_fetch_preserves_smaller_limit(self):
        out = _apply(
            "SELECT * FROM DPS_WIP ORDER BY WO OFFSET 0 ROWS FETCH NEXT 10 ROWS ONLY"
        )
        assert "OFFSET 0 ROWS" in out
        assert "FETCH NEXT 10 ROWS ONLY" in out
        assert "5000" not in out

    def test_offset_fetch_clamps_larger_limit(self):
        out = _apply(
            "SELECT * FROM DPS_WIP ORDER BY WO OFFSET 10 ROWS FETCH NEXT 6000 ROWS ONLY"
        )
        assert "OFFSET 10 ROWS" in out
        assert "FETCH NEXT 5000 ROWS ONLY" in out

    def test_offset_without_fetch_is_capped(self):
        out = _apply("SELECT * FROM DPS_WIP ORDER BY WO OFFSET 10 ROWS")
        assert "OFFSET 10 ROWS" in out
        assert "FETCH NEXT 5000 ROWS ONLY" in out


class TestSetOperations:
    def test_union_wrapped(self):
        out = _apply("SELECT WO FROM DPS_WIP UNION ALL SELECT WO FROM DPS_His_confirm")
        assert out.startswith("SELECT TOP 5000 * FROM (")
        assert "UNION ALL" in out

    def test_union_syntax_valid(self):
        sql = _apply("SELECT WO FROM DPS_WIP UNION ALL SELECT WO FROM DPS_His_confirm")
        sqlglot.parse_one(sql, read="tsql")

    def test_union_with_order_by(self):
        out = _apply(
            "SELECT WO FROM DPS_WIP UNION ALL SELECT WO FROM DPS_His_confirm ORDER BY WO"
        )
        assert "TOP 5000" in out
        assert "ORDER BY" in out
        # 关键：ORDER BY 必须在外层，不能在派生表里（否则 1033）
        sqlglot.parse_one(out, read="tsql")
        outer = sqlglot.parse_one(out, read="tsql")
        assert outer.args.get("order") is not None

    def test_union_with_order_by_is_valid_tsql_shape(self):
        """外层 ORDER BY + 外层 TOP，派生表内无 ORDER BY。"""
        out = _apply(
            "SELECT WO FROM DPS_WIP UNION ALL SELECT WO FROM DPS_His_confirm ORDER BY WO"
        )
        parsed = sqlglot.parse_one(out, read="tsql")
        subquery = parsed.args["from"].this
        assert isinstance(subquery, sqlglot.exp.Subquery)
        assert subquery.this.args.get("order") is None
