"""实体反查（库内存在性确认）的回归测试。

设计约束（来自生产库实测）：
- 只查语义层标了 lookable 的字段（慢字段 open 反查会把首轮拖慢 1.5s）
- 只查唯一命中的值（歧义时先定字段）
- 失败/超时返回「未确认」，**不等于不存在**
- 有缓存：同值只查一次
"""

from __future__ import annotations

import pytest

from app.capabilities.sap import entity_lookup
from app.capabilities.sap.entity_lookup import check_entity, clear_cache
from app.sqlgw.executor import ColumnMeta, QueryResult


@pytest.fixture(autouse=True)
def _clean_cache():
    clear_cache()
    yield
    clear_cache()


def _result(rows: int) -> QueryResult:
    return QueryResult(
        columns=[ColumnMeta("hit", "int")],
        rows=[[1]] * rows,
        total_rows=rows,
        truncated=False,
        duration_ms=1,
    )


class TestCheckEntity:
    def test_exists_true(self, monkeypatch, settings):
        monkeypatch.setattr("app.sqlgw.executor.execute", lambda *a, **k: _result(1))
        check = check_entity(settings=settings, view="V", column="C", value="x")
        assert check.exists is True
        assert check.confirmed

    def test_definitely_missing(self, monkeypatch, settings):
        monkeypatch.setattr("app.sqlgw.executor.execute", lambda *a, **k: _result(0))
        check = check_entity(settings=settings, view="V", column="C", value="x")
        assert check.exists is False
        assert check.definitely_missing
        assert "不存在" in check.hint()

    def test_failure_is_not_absence(self, monkeypatch, settings):
        """查询失败只能说明没查成，绝不能当成「值不存在」。"""

        def boom(*a, **k):
            raise RuntimeError("timeout")

        monkeypatch.setattr("app.sqlgw.executor.execute", boom)
        check = check_entity(settings=settings, view="V", column="C", value="x")
        assert check.exists is None
        assert not check.confirmed
        assert not check.definitely_missing
        assert "未能确认" in check.hint()

    def test_non_lookable_column_is_not_queried(self, settings, monkeypatch):
        called = {"n": 0}

        def spy(*a, **k):
            called["n"] += 1
            return _result(1)

        monkeypatch.setattr("app.sqlgw.executor.execute", spy)
        check = check_entity(settings=settings, view="V", column="C", value="x", lookable=False)
        assert check.exists is None
        assert called["n"] == 0, "未声明可反查的字段不能开反查口子"

    def test_empty_value_not_queried(self, settings, monkeypatch):
        called = {"n": 0}

        def spy(*a, **k):
            called["n"] += 1
            return _result(1)

        monkeypatch.setattr("app.sqlgw.executor.execute", spy)
        check = check_entity(settings=settings, view="V", column="C", value="   ")
        assert check.exists is None
        assert called["n"] == 0

    def test_value_is_parameterized(self, settings, monkeypatch):
        """必须是参数化查询 —— 值来自用户原话。"""
        seen: dict = {}

        def spy(sql, *, settings, params=None, preview_rows=None):
            seen["sql"] = sql
            seen["params"] = params
            return _result(1)

        monkeypatch.setattr("app.sqlgw.executor.execute", spy)
        check_entity(settings=settings, view="DPS_WIP", column="WO", value="a'b")
        assert seen["params"] == ["a'b"], "值必须走参数，不能拼进 SQL"
        assert "?" in seen["sql"]


class TestCache:
    def test_second_call_hits_cache(self, settings, monkeypatch):
        called = {"n": 0}

        def spy(*a, **k):
            called["n"] += 1
            return _result(1)

        monkeypatch.setattr("app.sqlgw.executor.execute", spy)
        check_entity(settings=settings, view="V", column="C", value="x")
        check_entity(settings=settings, view="V", column="C", value="x")
        assert called["n"] == 1

    def test_different_values_not_cached_together(self, settings, monkeypatch):
        called = {"n": 0}

        def spy(*a, **k):
            called["n"] += 1
            return _result(1)

        monkeypatch.setattr("app.sqlgw.executor.execute", spy)
        check_entity(settings=settings, view="V", column="C", value="a")
        check_entity(settings=settings, view="V", column="C", value="b")
        assert called["n"] == 2


class TestCacheEviction:
    def test_cache_is_bounded(self, settings, monkeypatch):
        monkeypatch.setattr("app.sqlgw.executor.execute", lambda *a, **k: _result(1))
        for i in range(entity_lookup._CACHE_MAX + 50):
            check_entity(settings=settings, view="V", column="C", value=f"v{i}")
        assert len(entity_lookup._cache) <= entity_lookup._CACHE_MAX


class TestLookableDefaults:
    def test_fast_fields_are_lookable(self):
        """实测 95ms 的字段开放反查。"""
        from app.semantic.values import ValueIndex

        index = ValueIndex.build(enum_values={})
        by_col = {f.column: f for f in index.fields}
        assert by_col["work_center"].lookable
        assert by_col["Cost_center"].lookable

    def test_slow_fields_are_not_lookable(self):
        """实测 1.2–1.5s 的字段不开放（会把首轮拖慢一倍以上）。"""
        from app.semantic.values import ValueIndex

        index = ValueIndex.build(enum_values={})
        by_col = {f.column: f for f in index.fields}
        for slow in ("WO", "machine", "user_id", "Product", "Routing", "Batch"):
            assert not by_col[slow].lookable, f"{slow} 不该开放反查"
