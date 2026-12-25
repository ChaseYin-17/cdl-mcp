"""行数上限注入（01 §4.3）。

T-SQL 的坑：
- `SELECT * FROM (查询带 ORDER BY) AS _q` 会报错 1033（派生表内不允许 ORDER BY）
- 所以简单 Select 直接加 TOP；集合运算包一层派生表
"""

from __future__ import annotations

from sqlglot import exp

# T-SQL 允许的最大 TOP 值
MAX_TOP = 2147483647


def enforce_top(ast: exp.Expression, max_rows: int) -> exp.Expression:
    """确保查询最多返回 max_rows 行。原地修改并返回。"""
    if isinstance(ast, (exp.Union, exp.Except, exp.Intersect)):
        return _wrap_set_operation(ast, max_rows)

    if isinstance(ast, exp.Select):
        return _apply_top(ast, max_rows)

    return ast


def _apply_top(select: exp.Select, max_rows: int) -> exp.Select:
    existing = select.args.get("limit")
    if existing is None:
        select.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
        return select

    options = existing.args.get("limit_options")
    if options is not None and (options.args.get("percent") or options.args.get("with_ties")):
        select.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
        return select

    current = None
    expr = existing.args.get("expression")
    if isinstance(expr, exp.Literal) and not expr.is_string:
        try:
            current = int(expr.this)
        except (TypeError, ValueError):
            current = None

    if current is None or current > max_rows:
        select.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
    return select


def _wrap_set_operation(node: exp.Expression, max_rows: int) -> exp.Expression:
    """集合运算外层包 TOP。

    如果原节点带 ORDER BY，sqlglot 会把它挂在 Union 上；
    这里把 ORDER BY 保留在外层，同时加 TOP，语义正确。
    """
    order = node.args.pop("order", None)
    wrapped = (
        exp.select("*")
        .from_(node.subquery("_q", copy=True))
        .limit(max_rows)
    )
    if order is not None:
        wrapped.set("order", order)
    return wrapped
