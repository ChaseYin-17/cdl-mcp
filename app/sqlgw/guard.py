"""SQL 只读网关 — 静态校验（01 §4.1）。

设计红线：
1. **禁止用 assert** —— `python -O` 会全部失效，一律 raise GuardError
2. 白名单同时校验 name / db / catalog（防 otherdb.dbo.DPS_WIP）
3. CTE 引用不是物理表，必须放行
4. SELECT INTO / EXEC / 危险函数一律拒绝
5. 所有 SQL 都必须过这里，不信任任何上游
"""

from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from app.core.errors import GuardError
from app.sqlgw import ast_utils


@dataclass(frozen=True)
class GuardedSQL:
    """校验通过的查询：sql 为改写后的 SQL（已注入权限、已加上限）。"""

    sql: str
    params: list[object]
    referenced_views: tuple[str, ...]


def parse_single(sql: str) -> exp.Expression:
    """解析为单条语句。"""
    if not sql or not sql.strip():
        raise GuardError("EMPTY_SQL", "SQL 为空")

    try:
        statements = sqlglot.parse(sql, read="tsql")
    except ParseError as exc:
        raise GuardError(
            "PARSE_ERROR",
            f"SQL 无法解析：{str(exc).splitlines()[0]}",
            hint="请检查语法，注意 T-SQL 用法（TOP 而不是 LIMIT）",
        ) from exc

    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        raise GuardError(
            "MULTI_STATEMENT",
            f"只允许单条 SELECT 语句，检测到 {len(statements)} 条",
            hint="请拆成单条查询",
        )
    return statements[0]


def check_read_only(ast: exp.Expression) -> None:
    """根节点必须是只读查询，且不含任何写操作节点。"""
    if not ast_utils.is_select_like(ast):
        raise GuardError(
            "NOT_SELECT",
            f"只允许 SELECT 查询，检测到 {type(ast).__name__}",
            hint="本系统仅支持数据查询",
        )

    if ast_utils.has_select_into(ast):
        raise GuardError("SELECT_INTO", "禁止 SELECT ... INTO（会创建新表）")

    if ast_utils.has_unsupported_limit_options(ast):
        raise GuardError(
            "UNSUPPORTED_LIMIT",
            "不支持 TOP PERCENT / WITH TIES，请使用普通 TOP N",
            hint="改用 TOP (N) 或去掉 PERCENT / WITH TIES",
        )

    forbidden = ast_utils.find_forbidden_nodes(ast)
    if forbidden:
        kinds = sorted({type(n).__name__ for n in forbidden})
        raise GuardError("FORBIDDEN_NODE", f"禁止使用：{'、'.join(kinds)}")

    funcs = ast_utils.find_forbidden_funcs(ast)
    if funcs:
        raise GuardError("FORBIDDEN_FUNC", f"禁止调用函数：{'、'.join(sorted(set(funcs)))}")

    hints = ast_utils.find_forbidden_table_hints(ast)
    if hints:
        raise GuardError(
            "FORBIDDEN_TABLE_HINT",
            f"禁止使用表提示：{'、'.join(sorted(set(hints)))}",
            hint="仅允许 WITH (NOLOCK) 或 READUNCOMMITTED",
        )

    tvfs = ast_utils.find_table_valued_functions(ast)
    if tvfs:
        raise GuardError(
            "FORBIDDEN_TABLE_FUNCTION",
            f"禁止在 FROM/APPLY 中调用表值函数：{'、'.join(sorted(set(tvfs)))}",
            hint="只能查询白名单视图或 CTE",
        )


def check_whitelist(ast: exp.Expression, allowed_views: set[str], allowed_db: str) -> tuple[str, ...]:
    """所有物理表必须在白名单内，且不得跨库。"""
    tables = ast_utils.table_references(ast)
    if not tables:
        raise GuardError("NO_TABLE", "查询必须引用至少一个数据视图")

    seen: list[str] = []
    for table in tables:
        name = table.name
        if not ast_utils.is_qualified_table(table, allowed_db):
            qualified = ".".join(p for p in (table.catalog, table.db, table.name) if p)
            raise GuardError(
                "CROSS_DATABASE",
                f"禁止跨库访问：{qualified}",
                hint=f"只能查询 {allowed_db} 库中的视图",
            )
        if name.lower() not in allowed_views:
            if name.lower().endswith("_base"):
                raise GuardError(
                    "BASE_TABLE_FORBIDDEN",
                    f"禁止直接访问基表：{name}",
                    hint="请使用对应的视图（去掉 _base 后缀）",
                )
            raise GuardError(
                "TABLE_NOT_ALLOWED",
                f"表不在允许范围内：{name}",
                hint=f"可用视图：{', '.join(sorted(allowed_views))}",
            )
        if name.lower() not in [s.lower() for s in seen]:
            seen.append(name)
    return tuple(seen)


def collect_column_refs(ast: exp.Expression) -> set[str]:
    """收集所有列名（用于后续校验列是否存在）。"""
    return {c.name.lower() for c in ast.find_all(exp.Column) if c.name}
