"""问题对齐闸门的回归测试。

核心要求：**只拦无歧义的情况**。判不出来（多键排序、窗口函数、方向词冲突）
必须放行——误伤正确 SQL 比不校验更糟。
"""

from __future__ import annotations

import pytest
import sqlglot

from app.core.errors import GuardError
from app.sqlgw.alignment import is_per_group_top, validate_question_alignment

V = "DPS_His_confirm"


def validate(question: str, sql: str) -> None:
    validate_question_alignment(question, sqlglot.parse_one(sql, read="tsql"))


def refused(question: str, sql: str) -> str:
    with pytest.raises(GuardError) as exc:
        validate(question, sql)
    return exc.value.code


class TestRowLimit:
    def test_recent_n_with_top_passes(self):
        validate("最近 10 条报工记录", f"SELECT TOP (10) * FROM {V} ORDER BY Startdttm DESC")

    def test_recent_n_without_top_is_refused(self):
        assert refused("最近 10 条报工记录", f"SELECT * FROM {V} ORDER BY Startdttm DESC") == "ROW_LIMIT_MISMATCH"

    def test_uppercase_top_is_detected(self):
        """回归点：问题不 casefold 时 `TOP 10 条` 会漏检，`top 10 条` 却能拦住。"""
        for question in ("TOP 10 条报工", "Top 10 条报工", "top 10 条报工"):
            assert refused(question, f"SELECT * FROM {V}") == "ROW_LIMIT_MISMATCH", question

    def test_bare_count_without_ranking_is_not_a_limit(self):
        """`10 条报工明细` 没有「最近/最新/前」或方向词，不是强制行数要求。"""
        validate("10 条报工明细", f"SELECT * FROM {V}")

    def test_wrong_top_count_is_refused(self):
        assert refused("最近 10 条报工记录", f"SELECT TOP (20) * FROM {V}") == "ROW_LIMIT_MISMATCH"

    def test_time_window_is_not_a_row_limit(self):
        """「最近 7 天」是时间窗口，不是取前 7 条 —— 必须放行。"""
        validate(
            "统计最近 7 天每天的报工数量",
            f"SELECT CAST(Startdttm AS date) d, COUNT(*) c FROM {V} GROUP BY CAST(Startdttm AS date)",
        )

    def test_earliest_n_requires_limit(self):
        assert refused("最早 5 条报工", f"SELECT * FROM {V} ORDER BY Startdttm ASC") == "ROW_LIMIT_MISMATCH"

    def test_top_in_cte_counts(self):
        validate(
            "最近 5 条报工",
            f"WITH q AS (SELECT TOP (5) * FROM {V} ORDER BY Startdttm DESC) "
            "SELECT * FROM q ORDER BY Startdttm DESC",
        )

    def test_percent_top_does_not_satisfy_row_limit(self):
        assert refused("最近 10 条报工", f"SELECT TOP (10) PERCENT * FROM {V}")

    def test_offset_fetch_next_n_counts(self):
        """回归点：`OFFSET 0 ROWS FETCH NEXT n` 是合法 T-SQL，旧实现当作无行数限制。"""
        validate(
            "最近 10 条报工",
            f"SELECT * FROM {V} ORDER BY Startdttm DESC OFFSET 0 ROWS FETCH NEXT 10 ROWS ONLY",
        )

    def test_offset_paging_is_not_first_n(self):
        """非 0 的 OFFSET 是翻页，不是「前 N 条」。"""
        assert refused(
            "最近 10 条报工",
            f"SELECT * FROM {V} ORDER BY Startdttm DESC OFFSET 20 ROWS FETCH NEXT 10 ROWS ONLY",
        )

    def test_offset_fetch_wrong_count_is_refused(self):
        assert refused(
            "最近 10 条报工",
            f"SELECT * FROM {V} ORDER BY Startdttm DESC OFFSET 0 ROWS FETCH NEXT 5 ROWS ONLY",
        )


class TestPerGroupTop:
    def test_detects_per_group_with_row_unit(self):
        assert is_per_group_top("每台设备各取最近 3 条报工")
        assert is_per_group_top("各个车间最新的 1 条记录")

    def test_detects_per_group_without_unit_word(self):
        """`每批次` / `每道工序` / `每位员工` 都是真分组。

        回归点：旧正则只认 `每(个|台|种|条)`，这三个都会掉进行数分支，
        把正确的窗口函数 SQL 判成「缺少 TOP N」。
        """
        for question in ("每批次最近 2 条报工", "每道工序最近 2 条", "每位员工最近 3 条"):
            assert is_per_group_top(question), question

    def test_time_units_are_not_groups(self):
        """`每天/每月/每年` 是时间窗口，不是分组。"""
        for question in ("每天最近 5 条报工", "每月最近 3 条", "每年最近 2 条"):
            assert not is_per_group_top(question), question

    def test_time_window_is_not_per_group(self):
        """没有「条/行/个」单位时不能判成分组取前 N。"""
        assert not is_per_group_top("每台设备最近 7 天的报工数")
        assert not is_per_group_top("统计每个车间的报废率")

    def test_global_top_is_refused(self):
        assert (
            refused("每台设备各取最近 3 条报工", f"SELECT TOP (3) * FROM {V} ORDER BY Startdttm DESC")
            == "PER_GROUP_TOP_MISSING"
        )

    def test_window_function_passes(self):
        validate(
            "每台设备各取最近 3 条报工",
            f"SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY machine "
            f"ORDER BY Startdttm DESC) rn FROM {V}) t WHERE rn <= 3",
        )

    def test_window_sql_passes_for_group_without_unit_word(self):
        """`每批次` 的正确写法不能被当成「缺少 TOP N」。"""
        validate(
            "每批次的最近 2 条报工",
            f"SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY Batch "
            f"ORDER BY Startdttm DESC) rn FROM {V}) t WHERE rn <= 2",
        )


class TestOrderDirection:
    def test_recent_implies_desc_but_multikey_unchecked(self):
        """多键排序 —— 判不出主键方向，放行。"""
        validate("最近 10 条报工", f"SELECT TOP (10) * FROM {V} ORDER BY Startdttm DESC, WO")

    def test_explicit_asc_mismatch_refused(self):
        assert (
            refused("最近 10 条报工按时间升序", f"SELECT TOP (10) * FROM {V} ORDER BY Startdttm DESC")
            == "ORDER_DIRECTION_MISMATCH"
        )

    def test_explicit_asc_match_passes(self):
        validate("最近 10 条报工按时间升序", f"SELECT TOP (10) * FROM {V} ORDER BY Startdttm ASC")

    def test_conflicting_directions_are_not_checked(self):
        """「按报废降序、相同按时间升序」—— 方向词针对不同列，不校验。"""
        validate(
            "按报废数量降序、相同则按时间升序取前 10 条",
            f"SELECT TOP (10) * FROM {V} ORDER BY [Scrap Q] DESC, Startdttm ASC",
        )

    def test_window_query_direction_unchecked(self):
        """外层 ORDER BY 单键升序，但 window 决定的才是业务顺序 —— 不校验。"""
        validate(
            "每台设备最新一条报工",
            f"SELECT * FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY machine "
            f"ORDER BY Startdttm DESC) rn FROM {V}) t WHERE rn = 1 ORDER BY machine",
        )

    def test_no_order_by_is_not_refused(self):
        """单值汇总没有 ORDER BY 很正常。"""
        validate("各车间报废率", f"SELECT Cell, SUM(CAST([Scrap Q] AS float)) s FROM {V} GROUP BY Cell")


class TestNoQuestion:
    def test_empty_question_passes(self):
        validate("", "SELECT 1 AS x")

    def test_unconstrained_question_passes(self):
        validate("各车间报废率", f"SELECT Cell, SUM(CAST([Scrap Q] AS float)) s FROM {V} GROUP BY Cell")
