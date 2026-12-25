"""resolve_values 的库内确认必须在线程池里跑。

回归点：`ResolveValuesTool.__call__` 是 async，但库内确认是同步 pyodbc 调用
（生产库实测 1.2–1.5 秒/字段）。在 async 函数里直接调会冻住单 worker 的事件循环，
所有人的 SSE 和工具心跳都会停。这里用一个并发 ticker 证明它确实让出了控制权。
"""

from __future__ import annotations

import asyncio
import time

import pytest

from app.capabilities.base import ToolContext
from app.capabilities.sap import entity_lookup
from app.capabilities.sap.entity_lookup import EntityCheck
from app.capabilities.sap.tools.schema_tools import ResolveValuesTool
from app.core.config import AppSettings
from app.semantic.registry import SemanticRegistry
from app.semantic.values import ValueIndex, set_value_index


@pytest.fixture
def settings(tmp_path) -> AppSettings:
    return AppSettings(_env_file=None, data_dir=tmp_path / "data", log_dir=tmp_path / "logs")


@pytest.fixture
def registry(semantic_dir) -> SemanticRegistry:
    return SemanticRegistry.from_directory(semantic_dir)


@pytest.fixture
def ctx(settings, registry) -> ToolContext:
    return ToolContext(settings=settings, registry=registry)


@pytest.fixture(autouse=True)
def _index_and_cache():
    set_value_index(ValueIndex.build(enum_values={}))
    entity_lookup.clear_cache()
    yield
    entity_lookup.clear_cache()


def _patch(monkeypatch, lookup: EntityCheck) -> None:
    """让 schema_tools 的延迟导入拿到固定结果的 check_entity。

    真正要验的是 schema_tools 里是否走了线程池，所以这里只替换最内层的
    同步函数，``run_sql_blocking`` 保持仓库真实实现（它自己会进线程池）。
    """

    def fake(**kwargs) -> EntityCheck:
        return lookup

    monkeypatch.setattr(entity_lookup, "check_entity", fake)


def _patch_slow(monkeypatch, delay: float, exists: bool | None) -> None:
    def slow(**kwargs) -> EntityCheck:
        time.sleep(delay)
        return EntityCheck(
            kwargs["value"], kwargs["view"], kwargs["column"], exists=exists
        )

    monkeypatch.setattr(entity_lookup, "check_entity", slow)


class TestLookupDoesNotBlockLoop:
    async def test_event_loop_stays_responsive_during_lookup(self, ctx, monkeypatch):
        """反查忙的时候，其它协程必须还能跑。

        同步实现下 ticker 几乎跑不起来（让不出控制权）。
        """
        ticks = {"n": 0}
        stop = {"done": False}

        async def ticker() -> None:
            while not stop["done"]:
                ticks["n"] += 1
                await asyncio.sleep(0)

        _patch_slow(monkeypatch, 0.15, exists=False)

        task = asyncio.create_task(ticker())
        await ResolveValuesTool()(ctx, {"text": "K8161"})
        stop["done"] = True
        await task

        # 同步实现会是 0–1 次；线程池实现能跑很多次
        assert ticks["n"] > 10, f"事件循环被冻住了（ticker 只跑了 {ticks['n']} 次）"

    async def test_missing_value_is_reported(self, ctx, monkeypatch):
        _patch(monkeypatch, EntityCheck("x", "v", "c", exists=False))
        res = await ResolveValuesTool()(ctx, {"text": "K8161"})
        assert res.payload["missing_values"]
        assert "不存在" in res.payload["warning"]

    async def test_existing_value_is_silent(self, ctx, monkeypatch):
        _patch(monkeypatch, EntityCheck("x", "v", "c", exists=True))
        res = await ResolveValuesTool()(ctx, {"text": "K8161"})
        assert not res.payload.get("missing_values")

    async def test_unconfirmed_value_is_not_reported_as_missing(self, ctx, monkeypatch):
        """查不到 ≠ 不存在：超时/权限失败不能告诉模型「这个值不存在」。"""
        _patch(monkeypatch, EntityCheck("x", "v", "c", exists=None))
        res = await ResolveValuesTool()(ctx, {"text": "K8161"})
        assert not res.payload.get("missing_values")

    async def test_non_lookable_field_is_not_checked(self, ctx, monkeypatch):
        calls = {"n": 0}

        def spy(**kwargs) -> EntityCheck:
            calls["n"] += 1
            return EntityCheck("x", "v", "c", exists=False)

        monkeypatch.setattr(entity_lookup, "check_entity", spy)
        # 971100770298 是 WO（实测 1.3s，未标 lookable），不该触发反查
        await ResolveValuesTool()(ctx, {"text": "971100770298"})
        assert calls["n"] == 0

async def test_lookup_count_is_capped(ctx, monkeypatch):
    calls = {"n": 0}

    def spy(**kwargs) -> EntityCheck:
        calls["n"] += 1
        return EntityCheck(kwargs["value"], kwargs["view"], kwargs["column"], exists=False)

    monkeypatch.setattr(entity_lookup, "check_entity", spy)
    text = " ".join(f"H{i:03d}" for i in range(100, 120))
    await ResolveValuesTool()(ctx, {"text": text})
    assert calls["n"] == 5
