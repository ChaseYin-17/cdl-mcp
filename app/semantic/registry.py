"""语义层注册表（02 文档 §5 / 01 §5）。

职责：
- 从 YAML 加载（初始种子 / 导出产物）
- 提供给 Agent 的检索能力：按问题找视图/字段、查指标口径
- 组装系统提示词（只放视图名 + 指标，字段明细按需返回）

线程安全：注册表加载后是只读的；语义层唯一入口是 data/semantic/*.yml。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import sqlglot
import yaml
from sqlglot import exp
from sqlglot.errors import ParseError

from app.core.errors import AppError, ErrorCode
from app.core.logging import get_logger
from app.semantic.models import (
    ColumnDef,
    MetricDef,
    MetricsFile,
    ViewDef,
)

logger = get_logger(__name__)

# 中文维度别名 → 语义维度键（与 scope.yml 的 dimension_map 对齐）
DIMENSION_ALIASES: dict[str, tuple[str, ...]] = {
    "plant": ("工厂", "厂区"),
    "cell": ("车间", "生产单元", "单元", "cell", "产线"),
    "cost_center": ("成本中心",),
    "work_center": ("工作中心", "机台", "工位"),
    "product_family": ("产品家族", "产品线", "品类"),
    "material": ("物料", "物料号", "产品编码", "料号"),
    "ops": ("工序", "工步", "制程"),
    "scrap_code": ("报废代码", "不良代码", "缺陷代码"),
    "fy": ("财年", "年度"),
}

_SQL_KEYWORDS = {
    "sum", "nullif", "count", "distinct", "from", "where", "cast", "as",
    "date", "today", "abs",
    "case", "when", "then", "else", "end", "coalesce", "isnull", "null",
    "over", "partition", "by", "asc", "desc", "and", "or", "not", "in",
    "is", "like", "between", "exists", "avg", "min", "max", "round",
    "floor", "ceiling", "try_cast", "try_convert", "convert", "dateadd",
    "datediff", "iif", "choose", "row_number", "rank", "dense_rank",
    "first_value", "last_value", "lag", "lead", "group", "having", "order",
    "select", "on", "join", "left", "right", "inner", "outer", "full",
    "cross", "apply", "union", "all", "top", "offset", "fetch", "next",
    "rows", "only", "with",
}

_MAX_ENUM_DISPLAY = 50


@dataclass
class SchemaMatch:
    """search_schema 的返回单元。"""

    view: str
    display_name: str
    score: float
    description: str
    matched_columns: list[ColumnDef] = field(default_factory=list)


@dataclass
class SemanticRegistry:
    views: dict[str, ViewDef] = field(default_factory=dict)
    metrics: dict[str, MetricDef] = field(default_factory=dict)
    metric_aliases: dict[str, str] = field(default_factory=dict)  # 别名 → 指标名
    wo_fact_cte: str = ""
    version: int = 0
    warnings: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------ 加载

    @classmethod
    def from_directory(
        cls,
        directory: Path,
        version: int = 1,
        allowed_views: set[str] | None = None,
    ) -> SemanticRegistry:
        reg = cls(version=version)
        views_dir = directory / "views"
        metrics_dir = directory / "metrics"

        if views_dir.exists():
            for f in sorted(views_dir.glob("*.yml")):
                try:
                    raw = yaml.safe_load(f.read_text(encoding="utf-8"))
                    view = ViewDef.model_validate(raw)
                except Exception as exc:
                    msg = f"视图定义 {f.name} 校验失败: {str(exc).splitlines()[0]}"
                    logger.error("semantic_view_invalid", file=f.name, error=str(exc))
                    raise AppError(ErrorCode.VALIDATION_ERROR, msg) from exc
                reg.views[view.view.lower()] = view

        if metrics_dir.exists():
            for f in sorted(metrics_dir.glob("*.yml")):
                try:
                    raw = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
                    parsed = MetricsFile.model_validate(raw)
                except Exception as exc:
                    msg = f"指标定义 {f.name} 校验失败: {str(exc).splitlines()[0]}"
                    logger.error("semantic_metric_invalid", file=f.name, error=str(exc))
                    raise AppError(ErrorCode.VALIDATION_ERROR, msg) from exc
                if parsed.wo_fact_sql:
                    reg.wo_fact_cte = parsed.wo_fact_sql.strip()
                for metric in parsed.metrics:
                    if metric.name in reg.metrics:
                        raise AppError(
                            ErrorCode.VALIDATION_ERROR, f"指标重名: {metric.name}"
                        )
                    reg.metrics[metric.name] = metric
                    for alias in metric.aliases:
                        reg.metric_aliases.setdefault(alias.lower(), metric.name)
                    reg.metric_aliases.setdefault(metric.name.lower(), metric.name)
                    reg.metric_aliases.setdefault(metric.display_name.lower(), metric.name)

        reg._validate_metric_sources()
        reg._validate_dimension_mappings()
        if allowed_views is not None:
            reg.apply_allowed_views(allowed_views)
        logger.info(
            "semantic_loaded",
            version=version,
            views=len(reg.views),
            metrics=len(reg.metrics),
        )
        return reg

    def apply_allowed_views(self, allowed_views: set[str]) -> None:
        """Drop views/metrics that are outside the configured scope_tables."""
        allowed = {v.lower() for v in allowed_views}
        removed_views = sorted(set(self.views) - allowed)
        for key in removed_views:
            self.views.pop(key, None)

        wo_tables = self._wo_fact_tables() if self.wo_fact_cte else set()
        kept_metrics: dict[str, MetricDef] = {}
        removed_metrics: list[str] = []
        for name, metric in self.metrics.items():
            if metric.source_view and metric.source_view.lower() not in self.views:
                removed_metrics.append(name)
                continue
            if metric.based_on == "WO_FACT" and not wo_tables.issubset(self.views):
                removed_metrics.append(name)
                continue
            kept_metrics[name] = metric
        self.metrics = kept_metrics

        aliases: dict[str, str] = {}
        for name, metric in self.metrics.items():
            for alias in metric.aliases:
                aliases.setdefault(alias.lower(), name)
            aliases.setdefault(metric.name.lower(), name)
            aliases.setdefault(metric.display_name.lower(), name)
        self.metric_aliases = aliases

        if removed_views:
            msg = f"语义层视图不在 scope_tables 中，已过滤: {', '.join(removed_views)}"
            self.warnings.append(msg)
            logger.warning("semantic_views_filtered", views=removed_views)
        if removed_metrics:
            msg = f"指标依赖的视图不在 scope_tables 中，已过滤: {', '.join(removed_metrics)}"
            self.warnings.append(msg)
            logger.warning("semantic_metrics_filtered", metrics=removed_metrics)

    def _wo_fact_columns(self) -> set[str]:
        if not self.wo_fact_cte:
            return set()
        try:
            ast = sqlglot.parse_one(self.wo_fact_cte + "\nSELECT 1", read="tsql")
        except ParseError as exc:
            raise AppError(ErrorCode.VALIDATION_ERROR, f"WO_FACT_SQL 解析失败: {exc}") from exc
        return {
            col.lower()
            for cte in ast.find_all(exp.CTE)
            for col in cte.this.named_selects
        }

    def _wo_fact_tables(self) -> set[str]:
        if not self.wo_fact_cte:
            return set()
        try:
            ast = sqlglot.parse_one(self.wo_fact_cte + "\nSELECT 1", read="tsql")
        except ParseError as exc:
            raise AppError(ErrorCode.VALIDATION_ERROR, f"WO_FACT_SQL 解析失败: {exc}") from exc
        ctes = {c.alias_or_name.lower() for c in ast.find_all(exp.CTE) if c.alias_or_name}
        tables: set[str] = set()
        for table in ast.find_all(exp.Table):
            name = (table.name or "").lower()
            if not name:
                continue
            if not table.db and not table.catalog and name in ctes:
                continue
            tables.add(name)
        return tables

    def _validate_metric_sources(self) -> None:
        """指标引用的视图必须存在；WO_FACT 指标引用的列必须由 CTE 产出。"""
        wo_columns = self._wo_fact_columns()
        for metric in self.metrics.values():
            if metric.source_view and metric.source_view.lower() not in self.views:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    f"指标 {metric.name} 引用了不存在的视图 {metric.source_view}",
                )
            if metric.based_on != "WO_FACT":
                continue
            if not wo_columns:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    f"指标 {metric.name} 基于 WO_FACT，但 WO_FACT_SQL 未产出任何列",
                )
            missing_dims = [d for d in metric.dimensions if d.lower() not in wo_columns]
            if missing_dims:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    f"指标 {metric.name} 的维度未在 WO_FACT_SQL 中产出: {', '.join(missing_dims)}",
                )
            if metric.default_time and metric.default_time.column.lower() not in wo_columns:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    f"指标 {metric.name} 的默认时间列 {metric.default_time.column} "
                    "未在 WO_FACT_SQL 中产出",
                )
            formula_tokens = {
                t.lower() for t in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", metric.formula)
            }
            formula_calls = {
                m.group(1).lower()
                for m in re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", metric.formula)
            }
            missing_formula = sorted(
                t
                for t in formula_tokens - _SQL_KEYWORDS - formula_calls
                if t not in wo_columns
            )
            if missing_formula:
                raise AppError(
                    ErrorCode.VALIDATION_ERROR,
                    f"指标 {metric.name} 的公式引用了 WO_FACT_SQL 未产出的列: "
                    f"{', '.join(missing_formula)}",
                )

    def _validate_dimension_mappings(self) -> None:
        """指标声明的维度必须在语义维度别名表里（否则提示词里无法翻译）。"""
        for metric in self.metrics.values():
            for dim in metric.dimensions:
                if dim not in DIMENSION_ALIASES:
                    self.warnings.append(f"指标 {metric.name} 的维度 {dim} 未在 DIMENSION_ALIASES 中定义")

    # ------------------------------------------------------------------ 查询

    def find_metric(self, name_or_alias: str) -> MetricDef | None:
        key = name_or_alias.strip().lower()
        metric_name = self.metric_aliases.get(key)
        if metric_name:
            return self.metrics.get(metric_name)
        # 子串兜底匹配（"良率是多少" → 良率）
        for alias, metric_name in self.metric_aliases.items():
            if alias and alias in key:
                return self.metrics.get(metric_name)
        return None

    def get_metrics(self, names: list[str]) -> tuple[list[MetricDef], list[str]]:
        """返回 (找到的指标, 未找到的名字)。"""
        found: list[MetricDef] = []
        missing: list[str] = []
        for name in names:
            metric = self.find_metric(name)
            if metric is None:
                missing.append(name)
            elif metric not in found:
                found.append(metric)
        return found, missing

    def all_view_summaries(self) -> list[dict]:
        return [
            {
                "view": v.view,
                "display_name": v.display_name,
                "description": v.description,
                "grain": v.grain,
            }
            for v in self.views.values()
        ]

    # ------------------------------------------------------------------ 检索

    def search_schema(self, query: str, limit: int = 5, max_columns: int = 15) -> list[SchemaMatch]:
        """按问题文本匹配视图与字段（确定性规则，非向量检索）。

        评分：
          - 视图名 / 中文名 / 描述命中 +3
          - 字段中文名命中 +2
          - 字段英文名命中 +1
          - 指标别名命中的指标，其关联视图 +2
        """
        q = query.lower().strip()
        if not q:
            return []

        # 先看问题是否命中指标，命中则给它的来源视图加权
        metric_boost: set[str] = set()
        for alias, metric_name in self.metric_aliases.items():
            if alias and alias in q:
                metric = self.metrics.get(metric_name)
                if metric:
                    if metric.source_view:
                        metric_boost.add(metric.source_view.lower())
                    if metric.based_on == "WO_FACT":
                        metric_boost.add("dps_his_confirm")

        matches: list[SchemaMatch] = []
        for view_key, view in self.views.items():
            score = 0.0
            matched: list[ColumnDef] = []

            if view_key in q or _display_name_matches(view.display_name, q):
                score += 3.0
            if view.grain and view.grain.lower() in q:
                score += 1.0
            if view_key in metric_boost:
                score += 2.0

            for col in view.columns:
                col_score = 0.0
                if col.display_name and col.display_name.lower() in q:
                    col_score += 2.0
                elif col.name.lower() in q or any(alias in q for alias in _column_aliases(col)):
                    col_score += 1.0
                if col_score > 0:
                    score += col_score
                    matched.append(col)

            if score > 0:
                matches.append(
                    SchemaMatch(
                        view=view.view,
                        display_name=view.display_name,
                        score=score,
                        description=view.description,
                        matched_columns=matched[:max_columns],
                    )
                )

        matches.sort(key=lambda m: m.score, reverse=True)
        return matches[:limit]

    # ------------------------------------------------------------------ 提示词

    def build_system_prompt(self, *, today: str, business_tz: str) -> str:
        """生成 SAP 能力提示词片段：只保留稳定方法论，数据规则交给工具返回的语义层说明。"""
        time_ranges = _resolve_time_ranges(today)
        lines: list[str] = [
            "## SAP 生产数据（sap_query）",
            "仅在问题涉及 SAP 生产数据（报工、在制、耗材、质量等）时使用本节流程；",
            "其他系统或文档类问题使用对应工具，不要到 SAP 视图里找。",
            "",
            "### 时间口径",
            "- 时间区间一律半开：[开始, 结束)",
            "- 生成 SQL 时必须使用具体日期字面量，禁止使用 GETDATE()",
            "- 用户未指定时间范围时，默认最近 30 天，并在回答中说明",
            "",
            "**「上个月」「本月」等相对时间必须用下面给出的具体日期，不要自己推算：**",
            *[f"  - {label}：{start} 至 {end}" for label, start, end in time_ranges],
            "",
            "### 语义层使用原则（稳定约束）",
            "- 字段含义、存储类型、枚举与脏值、指标公式、口径注意事项，一律以",
            "  search_schema / get_metric 返回的语义层说明为准；必须先查后用，不得凭记忆猜字段或口径。",
            "- 工具返回的 caveats / 注意事项是强制约束；写 SQL 时必须遵守类型转换、",
            "  去重、重复快照过滤、时间边界等要求。",
            "- 不要硬编码某个车间/工序的特殊规则或历史实测数字。",
            "- 只能查询被授权的视图；不得尝试查询 _base 基表，遇到这类请求必须明确拒绝。",
            "- 数据不存在、查不到记录或字段全为空时，直接说明事实与数据截止/口径限制，"
            "不要用其他口径或 0 代替；未来日期没有实际数据时说明尚未发生，"
            "不要用历史数据推算或给出预估数字。",
            "",
            "### 可用指标（公式、维度、注意事项与工单级 CTE 用 get_metric 获取）",
        ]
        for metric in self.metrics.values():
            lines.append(f"- {metric.display_name}({metric.name})：{metric.description}")
            if metric.pending_business_confirmation:
                lines.append("  （口径待业务确认，回答时应提示用户）")
        lines += ["", "### 可用数据视图（字段详情请先调用 search_schema）"]
        for view in self.views.values():
            lines.append(
                f"- {view.display_name}({view.view})：{view.description} 粒度：{view.grain}"
            )
        lines += [
            "",
            "### 查询流程",
            "1. 先用 search_schema 找到相关视图与字段；用户只给值时用 resolve_values 确认字段",
            "2. 涉及指标时用 get_metric 获取口径、注意事项与工单级 CTE",
            "3. 用 run_sql 执行查询（失败时阅读结构化错误并修正）",
            "4. 基于查询结果给出结论，并说明所用 SQL、数据范围和口径限制",
        ]
        return "\n".join(lines)

    def build_field_detail(self, view_name: str, columns: list[str] | None = None) -> str:
        """为提示词生成字段明细（供 search_schema 返回）。"""
        view = self.views.get(view_name.lower())
        if view is None:
            return ""
        cols = view.columns if columns is None else [c for c in view.columns if c.name in columns]
        lines = [f"{view.display_name}({view.view})：{view.description}", "字段："]
        for col in cols:
            extra = ""
            if col.enums:
                enum_items = list(col.enums.items())
                shown = enum_items[:_MAX_ENUM_DISPLAY]
                enums = "、".join(f"{k}={v}" for k, v in shown)
                if len(enum_items) > len(shown):
                    enums += f"…（共 {len(enum_items)} 个）"
                extra = f" 取值：{enums}"
            if col.dirty_values:
                # 空白值要写得看得见（'' 在提示词里会被忽略成「没有」）
                dirty = "、".join(
                    f"{'[空白]' if not k.strip() else k}={v}" for k, v in col.dirty_values.items()
                )
                extra += f" 需排除的脏值：{dirty}"
            if col.storage_type and col.storage_type != col.type.value:
                extra += f" [需 CAST 自 {col.storage_type}]"
            if col.confidence.value == "low":
                extra += " [含义未确认]"
            lines.append(f"  - {col.display_name}({col.name})：{col.description}{extra}")
        return "\n".join(lines)


def _resolve_time_ranges(today_str: str) -> list[tuple[str, str, str]]:
    """把相对时间预计算成绝对区间（半开）。

    为什么要代码算：模型自己算"上个月"经常出错——实测中它把「上个月」
    算成了「最近 30 天」（10-20 至 11-19），答案差了 35 个工单。
    直接给绝对日期，模型没有推算空间，也就没有出错空间。
    """
    from datetime import date, timedelta

    try:
        today = date.fromisoformat(today_str)
    except ValueError:
        return []

    month_start = today.replace(day=1)
    last_month_end = month_start
    last_month_start = (month_start - timedelta(days=1)).replace(day=1)
    last_7_start = today - timedelta(days=7)
    last_30_start = today - timedelta(days=30)
    tomorrow = today + timedelta(days=1)
    year_start = today.replace(month=1, day=1)

    def f(d: date) -> str:
        return d.isoformat()

    return [
        ("今天", f(today), f(tomorrow)),
        ("昨天", f(today - timedelta(days=1)), f(today)),
        ("最近 7 天", f(last_7_start), f(tomorrow)),
        ("最近 30 天", f(last_30_start), f(tomorrow)),
        ("本月", f(month_start), f(tomorrow)),
        ("上个月", f(last_month_start), f(last_month_end)),
        ("今年", f(year_start), f(tomorrow)),
    ]


def _column_aliases(col: ColumnDef) -> tuple[str, ...]:
    """字段的可匹配别名（用于中文问题命中）。"""
    base = {
        "WO": ("工单", "工单号"),
        "Batch": ("批次", "批次号"),
        "Cell": ("车间", "单元"),
        "cell": ("车间", "单元"),
        "ops": ("工序",),
        "Plant": ("工厂",),
        "Product": ("物料", "产品"),
        "Material": ("物料",),
        "Prod_family": ("产品家族",),
        "scrap_code": ("报废代码", "不良代码"),
        "scrap_desc": ("报废原因",),
        "Target Q": ("计划量", "计划数量"),
        "Target_Q": ("计划量", "计划数量"),
        "Yield Q": ("产量", "合格数"),
        "Yield_Q": ("产量", "合格数"),
        "Scrap Q": ("报废",),
        "Rework Q": ("返工",),
        "Startdttm": ("报工时间",),
        "machine": ("设备", "机台"),
        "Amount LC": ("金额", "成本"),
        "Quantity": ("数量",),
    }
    return base.get(col.name, ())


def format_metric_formula(formula: str, *, today: str) -> str:
    """Replace date placeholders with concrete business-date literals."""
    return formula.replace(":today", f"'{today}'")


def _display_name_matches(display_name: str, query: str) -> bool:
    """Match meaningful view-name terms without single-character false positives."""
    name = display_name.lower().strip()
    if not name:
        return False
    if name in query:
        return True
    # "数据" is a generic suffix shared by every view, not a routing signal.
    cleaned = re.sub(r"数据$", "", name)
    for part in re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]+", cleaned):
        if part.isascii():
            if len(part) >= 2 and part in query:
                return True
        elif len(part) >= 2 and (
            part in query or any(part[i : i + 2] in query for i in range(len(part) - 1))
        ):
            return True
    return False


def load_registry(
    directory: Path,
    version: int = 1,
    allowed_views: set[str] | None = None,
) -> SemanticRegistry:
    return SemanticRegistry.from_directory(
        directory, version=version, allowed_views=allowed_views
    )
