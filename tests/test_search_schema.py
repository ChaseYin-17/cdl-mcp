"""search_schema：视图名直查与空查询概览。"""

from __future__ import annotations

from app.capabilities.base import ToolContext
from app.capabilities.sap.tools.schema_tools import SearchSchemaTool
from app.semantic.registry import SemanticRegistry


class TestViewNameLookup:
    def test_view_name_matches(self, semantic_dir):
        registry = SemanticRegistry.from_directory(semantic_dir)
        matches = registry.search_schema("DPS_WIP")
        assert matches[0].view == "DPS_WIP"

    async def test_view_name_returns_full_columns(
        self, settings, semantic_dir
    ):
        registry = SemanticRegistry.from_directory(semantic_dir)
        ctx = ToolContext(settings=settings, registry=registry)
        res = await SearchSchemaTool()(ctx, {"query": "DPS_WIP"})
        detail = res.payload["matches"][0]["detail"]
        assert "WO" in detail
        assert "Prod_family" in detail


class TestEmptyQueryOverview:
    async def test_lists_all_view_summaries(
        self, settings, semantic_dir
    ):
        registry = SemanticRegistry.from_directory(semantic_dir)
        ctx = ToolContext(settings=settings, registry=registry)
        res = await SearchSchemaTool()(ctx, {"query": ""})
        assert "error" not in res.payload
        views = {v["view"] for v in res.payload["views"]}
        assert {"DPS_WIP", "DPS_His_confirm", "DPS_Consumables"} <= views
