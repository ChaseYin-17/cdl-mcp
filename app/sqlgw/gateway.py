"""SQL gateway entry: parse -> guard -> limit rows."""

from __future__ import annotations

from sqlglot import exp

from app.core.config import AppSettings
from app.sqlgw import alignment, guard, limits


def build_guarded_sql(
    sql: str,
    *,
    settings: AppSettings,
    question: str = "",
) -> guard.GuardedSQL:
    """Validate read-only SQL against the whitelist and enforce row limits."""
    ast = guard.parse_single(sql)

    # 1) read-only guard (SELECT INTO / EXEC / dangerous functions)
    guard.check_read_only(ast)

    # 2) allow-list (including database name and _base rejection)
    allowed_views = settings.allowed_views
    referenced = guard.check_whitelist(ast, allowed_views, settings.mssql_database.lower())

    # 3) question alignment
    if question:
        alignment.validate_question_alignment(question, ast)

    # 4) row cap
    ast = limits.enforce_top(ast, settings.mssql_max_rows)

    rewritten = ast.sql(dialect="tsql")
    return guard.GuardedSQL(sql=rewritten, params=[], referenced_views=referenced)


def check_syntax_only(sql: str, *, settings: AppSettings) -> None:
    ast = guard.parse_single(sql)
    guard.check_read_only(ast)
    guard.check_whitelist(ast, settings.allowed_views, settings.mssql_database.lower())


__all__ = ["build_guarded_sql", "check_syntax_only", "exp"]
