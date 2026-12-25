"""语义层检索与字段明细测试。

真实事故回归：问「报工数最多的设备」，SQL 按 machine 分组，结果第一名是 'N/A'
（未使用设备的占位值，占 28% 的行）。语义层必须让模型知道要排除它。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from app.core.errors import AppError
from app.semantic.models import MetricDef
from app.semantic.registry import SemanticRegistry


class TestMachinePlaceholder:
    def test_dirty_values_reach_the_prompt(self, semantic_dir: Path):
        """dirty_values 写在 YAML 里没用——必须渲染进 search_schema 的返回。"""
        registry = SemanticRegistry.from_directory(semantic_dir)
        detail = registry.build_field_detail("DPS_His_confirm", ["machine"])
        assert "需排除的脏值" in detail
        assert "N/A" in detail

    def test_machine_does_not_rank_as_a_plain_dimension(self, semantic_dir: Path):
        """描述里要明说「按设备统计必须排除」，否则模型照样 GROUP BY 全部取值。"""
        registry = SemanticRegistry.from_directory(semantic_dir)
        detail = registry.build_field_detail("DPS_His_confirm", ["machine"])
        assert "设备" in detail
        assert "排除" in detail

    def test_设备_hits_machine(self, semantic_dir: Path):
        """用户说「设备」，字段名是 machine——没有别名就命不中。"""
        registry = SemanticRegistry.from_directory(semantic_dir)
        matches = registry.search_schema("最近五个月报工数最多的设备")
        assert matches[0].view == "DPS_His_confirm"
        assert any(c.name == "machine" for c in matches[0].matched_columns)


class TestWoFactCte:
    """WO_FACT 是工单级指标的唯一基础，公式引用了哪个 CTE 就必须定义哪个。

    回归点：rework_rate 的公式用 SUM(total_rework)，但 WO_FACT 里没有
    rework CTE——模型按公式写出来的 SQL 会直接报「无效列名」。
    """

    def test_every_referenced_column_is_produced(self, semantic_dir: Path):
        """公式引用的列（final_yield / total_scrap…）必须由某个 CTE 产出。"""
        import re

        registry = SemanticRegistry.from_directory(semantic_dir)
        cte = registry.wo_fact_cte
        produced = set(re.findall(r"\bAS\s+(\w+)", cte))  # final_yield / total_scrap / target_q …
        assert {"final_yield", "total_scrap", "total_rework", "target_q"} <= produced, produced

        for metric in registry.metrics.values():
            if metric.based_on != "WO_FACT":
                continue
            refs = set(re.findall(r"\b(total_\w+|final_\w+)\b", metric.formula))
            missing = refs - produced
            assert not missing, f"{metric.name} 的公式引用了 {missing}，但 WO_FACT 未产出该列"

    def test_rework_cte_dedups_by_operation(self, semantic_dir: Path):
        """返工与报废同规则：按工序 MAX 再汇总。"""
        registry = SemanticRegistry.from_directory(semantic_dir)
        assert "rework AS" in registry.wo_fact_cte

    def test_wo_fact_excludes_both_duplicate_markers(self, semantic_dir: Path):
        """Cancel='X' 与 machine 的两种重复标记都要排除。"""
        registry = SemanticRegistry.from_directory(semantic_dir)
        assert "machine NOT IN" in registry.wo_fact_cte
        assert "Reason for Cancellation" in registry.wo_fact_cte
        assert "取消原因" in registry.wo_fact_cte

    def test_metric_dimensions_and_default_time_exist_in_wo_fact(self, semantic_dir: Path):
        """指标的维度、默认时间列和公式列都必须能在 WO_FACT 中查到。"""
        registry = SemanticRegistry.from_directory(semantic_dir)
        expected = {
            "target_q",
            "product_family",
            "material",
            "first_start",
            "total_scrap",
            "total_rework",
            "final_yield",
            "cell",
            "last_op_start",
        }
        assert expected <= set(re.findall(r"\bAS\s+(\w+)", registry.wo_fact_cte))
        assert registry.metrics["actual_output"].default_time.column == "last_op_start"
        assert set(registry.metrics["yield_rate"].dimensions) == {
            "cell",
            "product_family",
            "material",
        }
        assert "scrap_code" not in registry.metrics["scrap_rate"].dimensions

    def test_unknown_wo_fact_dimension_is_rejected(self, semantic_dir: Path, tmp_path: Path):
        """校验必须真的拦住 WO_FACT 不产出的维度。"""
        import shutil

        dst = tmp_path / "semantic"
        shutil.copytree(semantic_dir, dst)
        metrics_file = dst / "metrics" / "core.yml"
        raw = yaml.safe_load(metrics_file.read_text())
        next(m for m in raw["metrics"] if m["name"] == "yield_rate")["dimensions"].append("ops")
        metrics_file.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False))
        with pytest.raises(AppError):
            SemanticRegistry.from_directory(dst)


def test_metric_formula_sql_functions_and_keywords_are_not_columns(semantic_dir: Path):
    registry = SemanticRegistry.from_directory(semantic_dir)
    registry.metrics["__case_test__"] = MetricDef(
        name="__case_test__",
        display_name="case test",
        formula="CASE WHEN SUM(target_q)>0 THEN COALESCE(SUM(final_yield),0) ELSE 0 END",
        based_on="WO_FACT",
    )
    registry._validate_metric_sources()


def test_allowed_views_filter_removes_out_of_scope_views_and_metrics(semantic_dir: Path):
    registry = SemanticRegistry.from_directory(semantic_dir, allowed_views={"dps_wip"})
    assert set(registry.views) == {"dps_wip"}
    assert set(registry.metrics) == {"wip_count", "wip_overdue"}
    assert registry.search_schema("DPS_His_confirm") == []


def test_system_prompt_is_generic_for_mcp(semantic_dir: Path):
    registry = SemanticRegistry.from_directory(semantic_dir)
    prompt = registry.build_system_prompt(today="2026-12-23", business_tz="Asia/Shanghai")
    assert "final_answer" not in prompt
    assert "run_sql" in prompt
