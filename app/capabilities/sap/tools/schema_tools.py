"""search_schema / get_metric / resolve_values 工具（01 §3.2）。

三者都不调模型。前两个不访 SAP；resolve_values 会对**唯一命中且标了
lookable** 的值做一次库内存在性确认（这是唯一会碰到 SAP 的工具）。

那个确认是同步 pyodbc 调用（最慢实测 95ms），所以必须丢到线程池——
在 async 函数里直接调会冻住整个单 worker 事件循环。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from app.capabilities.base import ToolContext, ToolResult, ToolSpec, strict_object
from app.core.concurrency import run_sql_blocking
from app.semantic.registry import format_metric_formula
from app.semantic.values import get_value_index

MAX_ENTITY_LOOKUPS = 5


class SearchSchemaTool:
    name = "search_schema"
    spec = ToolSpec(
        name="search_schema",
        description=(
            "根据问题关键词查找相关的数据视图与字段。"
            "在写 SQL 之前必须先调用本工具，确认可用的视图名、字段名、枚举值与注意事项。"
            "返回的字段会标注「需 CAST」等提示。"
            "也支持传视图名（如 DPS_WIP / DPS_His_confirm）查看该视图完整字段清单；"
            "query 留空则列出全部视图概览。"
        ),
        parameters=strict_object(
            {
                "query": {
                    "type": "string",
                    "description": (
                        "要查找的内容，如「车间良率」「报废原因」「耗材成本」，"
                        "或视图名如「DPS_WIP」；留空列出全部视图概览"
                    ),
                },
                "limit": {
                    "type": ["integer", "null"],
                    "description": "最多返回几个视图，默认 3",
                },
            }
        ),
    )

    async def __call__(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        query = str(args.get("query") or "").strip()
        if not query:
            views = ctx.registry.all_view_summaries()
            return ToolResult(
                payload={
                    "views": views,
                    "hint": (
                        "用视图名作为 query 可查看完整字段清单，例如 query=\"DPS_WIP\""
                    ),
                },
                label=f"列出全部视图（{len(views)} 个）",
            )
        limit = args.get("limit") or 3
        try:
            limit = max(1, min(int(limit), 5))
        except (TypeError, ValueError):
            limit = 3

        matches = ctx.registry.search_schema(query, limit=limit)
        if not matches:
            return ToolResult(
                payload={
                    "matches": [],
                    "hint": (
                        "未找到相关视图。可用视图：" + "、".join(
                            v.display_name for v in ctx.registry.views.values()
                        )
                    ),
                },
                label=f"查找「{query}」（无匹配）",
            )

        payload = {
            "matches": [
                {
                    "view": m.view,
                    "display_name": m.display_name,
                    "description": m.description,
                    "detail": ctx.registry.build_field_detail(
                        m.view,
                        None
                        if m.view.lower() in query.lower()
                        else ([c.name for c in m.matched_columns] or None),
                    ),
                }
                for m in matches
            ]
        }

        # 顺便识别问题里的值属于哪个字段——模型常常忘记单独调 resolve_values
        index = get_value_index()
        if index is not None:
            hits = index.resolve_all(query)
            if hits:
                payload["resolved_values"] = [
                    {
                        "value": h.token,
                        "field": h.field.column,
                        "view": h.field.view,
                        "display_name": h.field.display_name,
                        "confidence": h.confidence,
                        "unique": h.unique,
                    }
                    for h in hits
                ]
                if any(not h.unique for h in hits):
                    payload["ambiguous_warning"] = (
                        "部分值可匹配多个字段，必须在 warnings 里说明选择依据"
                    )

        return ToolResult(
            payload=payload,
            label=f"查找「{query}」（命中 {len(matches)} 个视图）",
        )


class GetMetricTool:
    name = "get_metric"
    spec = ToolSpec(
        name="get_metric",
        description=(
            "获取业务指标的标准口径（定义、公式、默认时间范围、维度、注意事项）。"
            "涉及「良率」「报废率」「达成率」「产量」「在制」等指标时必须先调用，"
            "严格按返回的公式计算，不要自己发明算法。"
        ),
        parameters=strict_object(
            {
                "names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "指标名称或别名，如 [\"良率\"]、[\"yield_rate\",\"scrap_rate\"]",
                }
            }
        ),
    )

    async def __call__(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        names = args.get("names") or []
        if not isinstance(names, list) or not names:
            return ToolResult(
                payload={"error": "INVALID_ARGS", "message": "names 必须是非空数组"},
                label="获取指标口径",
            )

        found, missing = ctx.registry.get_metrics([str(n) for n in names])
        today = datetime.now(ZoneInfo(ctx.settings.business_tz)).strftime("%Y-%m-%d")
        payload: dict[str, Any] = {
            "metrics": [
                {
                    "name": m.name,
                    "display_name": m.display_name,
                    "description": m.description,
                    "formula": format_metric_formula(m.formula, today=today),
                    "unit": m.unit,
                    "based_on": m.based_on,
                    "source_view": m.source_view,
                    "default_time": m.default_time.model_dump() if m.default_time else None,
                    "dimensions": m.dimensions,
                    "caveats": m.caveats,
                    "pending_business_confirmation": m.pending_business_confirmation,
                }
                for m in found
            ]
        }
        if ctx.registry.wo_fact_cte:
            payload["wo_fact_sql"] = ctx.registry.wo_fact_cte
        if missing:
            payload["not_found"] = missing
            payload["available"] = [m.name for m in ctx.registry.metrics.values()]

        label = (
            f"获取指标口径（{'、'.join(m.display_name for m in found)}）"
            if found
            else "获取指标口径（未找到）"
        )
        return ToolResult(payload=payload, label=label)


class ResolveValuesTool:
    """识别用户直接说出的字段值属于哪个字段。

    这是解决「CS24090 是 Cell 还是 machine」的工具化方案：
    模型在不确定时调用它，而不是猜。
    """

    name = "resolve_values"
    spec = ToolSpec(
        name="resolve_values",
        description=(
            "识别问题中出现的编码/名称属于哪个字段。"
            "当用户直接给出一个值（如设备号 CS24090、工单号 971100770298、车间名 Porocoat）"
            "而没有说明字段名时，必须先调用本工具确认它属于哪个字段，再写 SQL。"
            "猜错字段会得到 0 行或错误结果。"
        ),
        parameters=strict_object(
            {
                "text": {
                    "type": "string",
                    "description": "用户原话或其中包含编码的片段",
                }
            }
        ),
    )

    async def __call__(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        text = str(args.get("text") or "").strip()
        if not text:
            return ToolResult(
                payload={"error": "EMPTY_TEXT", "message": "text 不能为空"},
                label="识别字段值",
            )

        index = get_value_index()
        if index is None:
            return ToolResult(
                payload={"error": "INDEX_UNAVAILABLE", "message": "字段值索引未加载"},
                label="识别字段值",
            )

        hits = index.resolve_all(text)
        if not hits:
            return ToolResult(
                payload={
                    "resolved": [],
                    "hint": (
                        "未识别出已知字段值。可能是自由文本（如产品家族名），"
                        "此时请用 search_schema 找字段，或按枚举字段的取值匹配。"
                    ),
                },
                label="识别字段值（无匹配）",
            )

        payload = {
            "resolved": [
                {
                    "value": h.token,
                    "field": h.field.column,
                    "view": h.field.view,
                    "display_name": h.field.display_name,
                    "confidence": h.confidence,
                    "unique": h.unique,
                    "alternatives": [
                        {"field": a.column, "view": a.view, "display_name": a.display_name}
                        for a in h.alternatives
                    ],
                }
                for h in hits
            ]
        }

        warnings: list[str] = []

        # 库内确认：格式匹配只能告诉你「像哪个字段」，不能告诉你「值存不存在」。
        # 格式对但值不存在时 SQL 会静默返回 0 行，模型很容易把这个 0 当结论。
        # 只对**唯一命中**的值做确认：多字段歧义时先让模型/用户定字段，
        # 每个候选都反查会把 1.5 秒的最慢查询叠加好几倍。
        missing = await _confirm_unique_hits(ctx.settings, hits)
        if missing:
            payload["missing_values"] = [
                {"value": check.value, "view": check.view, "field": check.column}
                for check in missing
            ]
            # 文案由 EntityCheck.hint() 统一给出，这里不另写一份
            warnings.append(
                "；".join(check.hint() for check in missing)
                + "。请核对输入的编码，或确认该值确实属于其他字段。"
            )

        ambiguous = [h for h in hits if not h.unique]
        if ambiguous:
            warnings.append(
                "存在多个字段可匹配："
                + "；".join(h.describe() for h in ambiguous)
                + "。请在回答的 warnings 中说明你选择的字段。"
            )
        if warnings:
            payload["warning"] = " ".join(warnings)

        label = "识别字段值（" + "、".join(f"{h.field.column}={h.token}" for h in hits) + "）"
        return ToolResult(payload=payload, label=label)


async def _confirm_unique_hits(settings: Any, hits: list) -> list:
    """对唯一命中的值做库内存在性确认，返回确认不存在的那些。

    只查 ``lookable`` 字段（语义层按实测耗时标注的）：
    生产库 TOP(1) 全扫在 user_id/WO/machine 上要 1.2–1.5 秒，高频查询会把
    首轮拖慢一倍以上，所以只对快字段开放。慢字段仍靠格式识别，不做确认。

    走 run_sql_blocking：pyodbc 是同步阻塞调用，直接 await 不了，
    必须进线程池（同时受全局 SQL 并发限额约束）。
    """
    from app.capabilities.sap.entity_lookup import check_entity

    missing: list = []
    lookups = 0
    for hit in hits:
        if not hit.unique or len(hit.token) > 128:
            continue
        field = hit.field
        if not getattr(field, "lookable", False):
            continue
        if lookups >= MAX_ENTITY_LOOKUPS:
            break
        lookups += 1
        check = await run_sql_blocking(
            check_entity,
            settings=settings,
            view=field.view,
            column=field.column,
            value=hit.token,
            lookable=True,
        )
        if check.definitely_missing:
            missing.append(check)
    return missing
