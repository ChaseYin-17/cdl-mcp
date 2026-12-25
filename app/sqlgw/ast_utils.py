"""sqlglot AST 辅助函数。

集中处理 T-SQL 方言下的 AST 结构与版本差异。
**任何依赖 sqlglot 内部结构的逻辑都必须放在这里**，便于升级时集中修改。
"""

from __future__ import annotations

from sqlglot import exp

# 明确禁止的节点类型
FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.TruncateTable,
    exp.Grant,
    exp.Into,  # SELECT ... INTO
    exp.Command,  # EXEC / EXECUTE / sp_* 等
)

# 明确禁止的函数（不区分大小写）
FORBIDDEN_FUNCS: frozenset[str] = frozenset(
    {
        "OPENROWSET",
        "OPENQUERY",
        "OPENDATASOURCE",
        "XP_CMDSHELL",
        "SP_EXECUTESQL",
        "BULKINSERT",
    }
)

# Only non-blocking read hints are allowed on whitelisted views.
ALLOWED_TABLE_HINTS: frozenset[str] = frozenset({"NOLOCK", "READUNCOMMITTED"})

# 允许作为查询根的节点：Select 或集合运算（Union/Except/Intersect）
SET_OPERATIONS: tuple[type[exp.Expression], ...] = (
    exp.Union,
    exp.Except,
    exp.Intersect,
)


def is_select_like(node: exp.Expression) -> bool:
    """根节点是否是「只读查询」。

    - Select：普通查询
    - Union/Except/Intersect：集合运算，但每个分支必须都是 Select
    """
    if isinstance(node, exp.Select):
        return True
    if isinstance(node, SET_OPERATIONS):
        # 只看两个集合分支；WITH/ORDER BY 等修饰挂在 Union 的其他 arg 上，
        # 不能一起传给 is_select_like（否则 WITH ... UNION ALL 被误判成 NOT_SELECT）。
        branches = [
            node.args.get(key) for key in ("this", "expression")
        ]
        children = [child for child in branches if isinstance(child, exp.Expression)]
        return bool(children) and all(is_select_like(child) for child in children)
    return False


def iter_set_operation_branches(node: exp.Expression):
    """遍历集合运算的各分支（递归）。"""
    if isinstance(node, SET_OPERATIONS):
        for key in ("this", "expression"):
            child = node.args.get(key)
            if isinstance(child, exp.Expression):
                yield from iter_set_operation_branches(child)
    else:
        yield node


def collect_cte_names(ast: exp.Expression) -> set[str]:
    """CTE 名称集合（小写）。CTE 引用不应被当成物理表。"""
    return {c.alias_or_name.lower() for c in ast.find_all(exp.CTE) if c.alias_or_name}


def is_qualified_table(table: exp.Table, allowed_db: str) -> bool:
    """表是否带有非法的库/目录限定。

    `otherdb.dbo.DPS_WIP` 会被解析成 catalog=otherdb, db=dbo, name=DPS_WIP；
    只比较 name 会放行，所以必须检查 catalog/db。
    """
    catalog = (table.catalog or "").lower()
    db = (table.db or "").lower()
    if catalog and catalog not in {"", allowed_db}:
        return False
    return not (db and db not in {"", "dbo"})


def has_select_into(ast: exp.Expression) -> bool:
    """检测 SELECT ... INTO（会被解析成 Select + Into 子节点）。"""
    return ast.find(exp.Into) is not None

def has_unsupported_limit_options(ast: exp.Expression) -> bool:
    """Reject TOP ... PERCENT / WITH TIES, which do not enforce a row cap."""
    nodes = [*ast.find_all(exp.Limit), *ast.find_all(exp.Fetch)]
    for node in nodes:
        options = node.args.get("limit_options")
        if options is not None and (options.args.get("percent") or options.args.get("with_ties")):
            return True
    return False


def find_forbidden_nodes(ast: exp.Expression) -> list[exp.Expression]:
    found: list[exp.Expression] = []
    for node in ast.walk():
        if isinstance(node, FORBIDDEN_NODES):
            found.append(node)
    return found


def find_forbidden_funcs(ast: exp.Expression) -> list[str]:
    names: list[str] = []
    for node in ast.find_all(exp.Anonymous):
        fname = (node.name or "").upper()
        if fname in FORBIDDEN_FUNCS:
            names.append(fname)
    return names


def find_forbidden_table_hints(ast: exp.Expression) -> list[str]:
    """Return table hints outside the read-only allowlist."""
    found: list[str] = []
    for hint in ast.find_all(exp.WithTableHint):
        for expr in hint.expressions:
            name = (getattr(expr, "name", "") or "").upper()
            if name not in ALLOWED_TABLE_HINTS:
                found.append(name or "UNKNOWN")
    return found


def find_table_valued_functions(ast: exp.Expression) -> list[str]:
    """Return table-valued functions used as FROM/APPLY sources."""
    found: list[str] = []
    for lateral in ast.find_all(exp.Lateral):
        source = lateral.this
        if isinstance(source, (exp.Subquery, exp.Select, exp.Union, exp.Except, exp.Intersect)):
            continue
        name = getattr(source, "name", "") or type(source).__name__
        found.append(str(name))
    for table in ast.find_all(exp.Table):
        if isinstance(table.this, exp.Func):
            found.append(str(getattr(table.this, "name", "") or type(table.this).__name__))
    return found


def is_cte_reference(table: exp.Table, cte_names: set[str]) -> bool:
    """是否是 CTE 引用。

    只有**未带 schema/catalog 限定**的同名表才算 CTE 引用：`dbo.DPS_WIP`
    在 SQL Server 中不会解析成名为 DPS_WIP 的 CTE，不能因为 CTE 同名
    就把物理表从白名单校验 / 权限注入里跳过（可绕过 `_base` 禁令与行级权限）。
    """
    if table.db or table.catalog:
        return False
    return (table.name or "").lower() in cte_names


def table_references(ast: exp.Expression) -> list[exp.Table]:
    """所有物理表引用（排除未限定的 CTE 引用）。"""
    ctes = collect_cte_names(ast)
    out: list[exp.Table] = []
    for table in ast.find_all(exp.Table):
        if is_cte_reference(table, ctes):
            continue
        out.append(table)
    return out



