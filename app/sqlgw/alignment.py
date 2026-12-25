"""问题对齐校验：拒绝语法合法、但没实现问题关键约束的 SQL（01 §4.4）。

只做三件事，**判不出来就不校验**（宁可放过，不可误伤正确 SQL）：

  1. 显式行数：「最近/最新/前 N 条」→ SQL 最外层必须有 TOP N（或主来源 CTE 里）
  2. 分组取前 N：「每个/各 … 前 N」→ 必须走窗口排名，不能是全局 TOP N
  3. 排序方向：「最近/最新 N 条」隐含倒序；明确「升序/降序」时校验外层单键方向

为什么必须保守：
- 多键排序里「升序」很可能是在讲第二、三个键（「按报废降序、相同按时间升序」）
- 带窗口函数的查询，外层 ORDER BY 常常只是展示顺序，方向由 PARTITION BY 决定
- 拿方向词去卡这两种结构会误伤正确 SQL，比不校验更糟
"""

from __future__ import annotations

import re

from sqlglot import exp

from app.core.errors import GuardError

# 时间词**必须带行单位**（条/行/个/名/笔），否则「最近 7 天」会被当成「取前 7 条」，
# 把「统计最近 7 天每天的报工数量」误判成分组取前 N。
_RECENT_ROWS = re.compile(r"(?:最近|最新|前|top\s*|top\s*的)\s*的?\s*(\d+)\s*[条件和]?\s*[条行个名笔]")
_EARLIEST_ROWS = re.compile(r"最早\s*的?\s*(\d+)\s*[条行个名笔]")

# 「每个分组各取前 N」这类问法不能用底层 TOP N 实现，必须按分组做窗口排名。
#
# 不能用 `每(个|台|种|条)` 这种限定：`每批次`、`每道工序`、`每位员工` 都是真分组，
# 漏掉它们会掉进行数分支，把正确的窗口函数 SQL 判成「缺少 TOP N」。
# 但 `每天/每月/每年` 是**时间窗口**不是分组，必须排除，否则
# 「每天最近 5 条报工」会被要求改成分组排名。
_PER_GROUP = re.compile(r"(?:每|各)(?![天日周月年\d])")

_DESC_WORDS = ("降序", "从高到低", "从大到小", "由高到低", "由大到小", "倒序", "逆序")
_ASC_WORDS = ("升序", "从低到高", "从小到大", "由低到高", "由小到大", "正序")


def _offset_start(offset: exp.Expression | None) -> int | None:
    """OFFSET 的起始行（0 = 从头）。判不出来返回 None。"""
    if offset is None:
        return None
    value = offset.args.get("expression")
    if isinstance(value, exp.Literal) and value.is_int:
        return int(value.this)
    return None


def _limit_shape(
    limit: exp.Expression | None, offset: exp.Expression | None = None
) -> tuple[int | None, bool]:
    """返回 (行数, 是否有 OFFSET/PERCENT/TIES 等非纯「前 N 条」的修饰)。

    T-SQL 有两种写法：`TOP (n)` 与 `OFFSET 0 ROWS FETCH NEXT n ROWS ONLY`。
    后者在 sqlglot 里是 ``Fetch``（行数在 ``count`` 而非 ``expression``），
    且只有 offset 为 0 时才等价于「前 N 条」——非 0 是翻页，不是取前 N。

    sqlglot 总是把 ``LimitOptions`` 挂上（无选项时 args 为空字典），
    所以要检查里面**是否真有**选项，不能只看对象存在。
    """
    if limit is None:
        return None, False

    if isinstance(limit, exp.Fetch):
        count = limit.args.get("count")
        if not isinstance(count, exp.Literal) or not count.is_int:
            return None, False
        start = _offset_start(offset)
        # offset 缺失（语法上不合法，但不要在这里报）、非 0（是翻页）都不算「前 N」。
        if start != 0:
            return None, False
        # FETCH 必然带 `rows=True`（那只是 `ROWS` 这个语法词，不是修饰）。
        # 真正要排除的只有 PERCENT / WITH TIES。
        options = limit.args.get("limit_options")
        has_options = bool(
            options is not None
            and (options.args.get("percent") or options.args.get("with_ties"))
        )
        return int(count.this), has_options

    value = limit.args.get("expression")
    if not isinstance(value, exp.Literal) or not value.is_int:
        return None, False
    options = limit.args.get("limit_options")
    has_options = bool(options is not None and any(options.args.values()))
    # TOP 后面跟 OFFSET 是不可能的组合；不额外处理。
    return int(value.this), has_options


def _top_satisfied(root: exp.Expression, expected: int) -> bool:
    """外层写 TOP N / FETCH NEXT N，或把限制放在主数据来源的 CTE 里，都算满足。"""
    if not isinstance(root, exp.Select):
        return False
    offset = root.args.get("offset")
    rows, has_options = _limit_shape(root.args.get("limit"), offset)
    if rows == expected and not has_options:
        return True
    # 外层已经有行数/翻页约定，但不是期望的那个：不进 CTE 分支，直接判不满足
    if root.args.get("limit") is not None or offset is not None:
        return False
    # sqlglot 不同版本把 WITH/FROM 挂在 "with"/"from" 或 "with_"/"from_" 上，
    # 这里两种都试一次，免得升级 sqlglot 后这条闸门静默失效。
    with_ = root.args.get("with") or root.args.get("with_")
    source = root.args.get("from") or root.args.get("from_")
    if with_ is None or not isinstance(source, exp.From) or not isinstance(source.this, exp.Table):
        return False
    name = (source.this.name or "").casefold()
    for cte in with_.expressions:
        if (cte.alias_or_name or "").casefold() != name:
            continue
        inner = cte.this.unnest()
        if not isinstance(inner, exp.Select):
            return False
        rows, has_options = _limit_shape(
            inner.args.get("limit"), inner.args.get("offset")
        )
        return rows == expected and not has_options
    return False


def is_per_group_top(question: str) -> bool:
    """「每个/各 分组各取前 N」：必须按分组做窗口排名，不能用底层 TOP N。"""
    if not (_PER_GROUP.search(question) or "分别" in question):
        return False
    return bool(_RECENT_ROWS.search(question) or _EARLIEST_ROWS.search(question))


def _required_order_direction(question: str, *, row_limit_question: bool) -> bool | None:
    """问题明确要求的排序方向（True = 降序）；判不出来返回 None，不校验。"""
    q = question.casefold()
    has_desc = any(word in q for word in _DESC_WORDS)
    has_asc = any(word in q for word in _ASC_WORDS)
    if has_desc and has_asc:
        # 两个方向同时出现：那些词是针对**某一列**的，闸门分不清它管哪个键
        return None
    if has_desc:
        return True
    if has_asc:
        return False
    if row_limit_question and re.search(r"最近|最新", q):
        return True
    return None


def _outer_order_direction(root: exp.Expression) -> bool | None:
    """最外层 ORDER BY 主键的方向（True = DESC）；判断不了返回 None。

    只认**单键**、平铺的一层 SELECT、无窗口函数、无 CTE 的最外层排序。
    """
    if not isinstance(root, exp.Select):
        return None
    # 同 _top_satisfied：两种键名都认，避免版本差异导致误判
    if root.args.get("with") is not None or root.args.get("with_") is not None:
        return None
    if root.find(exp.Window) is not None:
        return None
    order = root.args.get("order")
    if order is None:
        return None
    keys = [key for key in order.expressions if isinstance(key, exp.Ordered)]
    if len(keys) != 1:
        return None
    return bool(keys[0].args.get("desc"))


def validate_question_alignment(question: str, ast: exp.Expression) -> None:
    """校验 SQL 是否实现了问题的关键约束。不通过抛 GuardError。"""
    if not question or not question.strip():
        return

    # 先 casefold：正则里写的是小写 `top`，但用户/前端常写 `TOP 10 条`。
    # 不归一就会出现「同一问题换大小写就放行」——已验证会漏检。
    question = question.casefold()

    per_group = is_per_group_top(question)
    match = None if per_group else _RECENT_ROWS.search(question)
    earliest = None if per_group else _EARLIEST_ROWS.search(question)

    if per_group:
        # 分组取前 N：最外层不该有 TOP，且必须出现窗口排名
        if not ast.find(exp.Window):
            raise GuardError(
                "PER_GROUP_TOP_MISSING",
                "问题要求「每个分组各取前 N 条」，但 SQL 没有按分组排名（缺少 ROW_NUMBER 等窗口函数）",
                hint=(
                    "用 ROW_NUMBER() OVER (PARTITION BY <分组键> ORDER BY <排序键>) 排名后，"
                    "在外层 WHERE rn <= N；不要用最外层 TOP N，那只会返回全局前 N 条"
                ),
            )
        return

    expected: int | None = None
    if match:
        expected = int(match.group(1))
    elif earliest:
        expected = int(earliest.group(1))

    if expected is not None and not _top_satisfied(ast, expected):
        raise GuardError(
            "ROW_LIMIT_MISMATCH",
            f"问题要求返回 {'最早' if earliest else '最近/前'} {expected} 条，但 SQL 没有限制为 {expected} 行",
            hint=f"在最外层加 TOP ({expected})；或在主数据来源的 CTE 里写 TOP ({expected})",
        )

    direction = _required_order_direction(question, row_limit_question=expected is not None)
    if direction is None:
        return
    actual = _outer_order_direction(ast)
    if actual is None or actual == direction:
        return
    raise GuardError(
        "ORDER_DIRECTION_MISMATCH",
        f"问题要求{'降序' if direction else '升序'}排列，但 SQL 最外层 ORDER BY 是"
        f"{'升序' if direction else '降序'}",
        hint=f"把最外层 ORDER BY 改成 {'DESC' if direction else 'ASC'}",
    )
