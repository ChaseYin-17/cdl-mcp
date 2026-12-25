"""字段值索引：从「值」反查「字段」。

解决的问题（真实案例）：
    用户说「CS24090 上个月做了多少工单」，但 CS24090 是 machine（设备号），
    不是 Cell（车间）。用户不会说"按 machine 字段过滤"，
    模型也不知道 CS24090 属于哪个字段——如果猜成 Cell，查出来是 0 行。

做法（两层，确定性、不调模型）：
   1. **值字典**：低基数字段（Cell / work_center / Cost_center / ops / scrap_code…）
      全量载入内存，用户输入的值做精确匹配。
   2. **格式规则**：高基数字段（WO / machine / Batch / Product / user_id…）
      无法全量载入，用正则描述格式。
      例如 CS24090 → ^CS\\d{5}$ → machine（且只匹配 machine，work_center 是 ^[A-Z]\\d{3}$）

为什么不用向量检索：字段值匹配必须是精确的。向量相似度会把 CS24090
和 CS25170 判成"相似"，那正是我们要避免的错误。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.core.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class ValueField:
    """一个可被「值」识别的字段。

    view/column 指向物理位置，aliases 用于在提示词里给出可读说明。
    """

    view: str
    column: str
    display_name: str
    # 该字段的全部取值（低基数字段）；为空表示用 pattern 识别
    values: frozenset[str] = frozenset()
    # 值的格式规则（高基数字段）
    pattern: re.Pattern[str] | None = None
    # 值样例（提示词里给模型看，帮助它理解字段长什么样）
    samples: tuple[str, ...] = ()
    # 这个字段是否适合直接 WHERE 过滤（有些字段是内部编码，不常被用户直接引用）
    user_facing: bool = True
    # 是否允许拿具体值去库里反查存在性。
    # 生产库实测 TOP(1) 全扫耗时：user_id 1.5s / WO 1.3s / machine 1.2s /
    # work_center 95ms。高频字段开销大，但值不存在时的代价（静默 0 行）更大，
    # 所以只把**全扫最快**的几个字段设为可反查，并在调用方加缓存与唯一命中约束。
    lookable: bool = False

    def matches(self, token: str) -> bool:
        """token 是否属于该字段。"""
        if self.values and token in self.values:
            return True
        return bool(self.pattern is not None and self.pattern.fullmatch(token))
    @property
    def kind(self) -> str:
        return "enum" if self.values else "pattern"


@dataclass
class ValueResolution:
    """一次值识别的结果。"""

    token: str
    field: ValueField
    # 是否唯一（有歧义时 confidence 降低）
    unique: bool
    # 若多个字段都能匹配，这里是全部候选
    alternatives: list[ValueField] = field(default_factory=list)

    @property
    def confidence(self) -> str:
        if self.unique:
            # 精确枚举命中比格式命中更可信
            return "high" if self.field.kind == "enum" else "medium"
        return "low"

    def describe(self) -> str:
        """给人类/模型看的说明，用于 warnings。"""
        base = f"「{self.token}」识别为 {self.field.display_name}（{self.field.view}.{self.field.column}）"
        if not self.unique:
            alts = "、".join(
                f"{f.display_name}({f.view}.{f.column})" for f in self.alternatives
            )
            base += f"，但也能匹配 {alts}，请确认口径"
        return base


# 高基数字段的格式规则（顺序无关，但要互斥——见 test_value_resolver）
# 是否 `lookable` 依据生产库实测（2026-12-07，TOP(1) 全扫耗时）：
#   user_id 1,530ms / WO 1,302ms / machine 1,201ms / Product 517ms / Batch -
#   work_center 95ms / Cost_center 95ms（视图无可用索引，"存在"与"不存在"同速）
# 只把扫描快的字段开放反查；慢的仍靠 formats 识别，不做库内确认。
_PATTERN_SPECS: tuple[tuple[str, str, str, str, tuple[str, ...], bool], ...] = (
    # (view, column, display_name, regex, samples, lookable)
    (
        "DPS_His_confirm",
        "WO",
        "工单号",
        r"971\d{9}",
        ("971100770298", "971100768586"), False
    ),
    (
        "DPS_His_confirm",
        "machine",
        "设备号",
        # CS + 5 位数字，或 971 + 8 位数字（与 WO 的 12 位区分）
        r"(?:CS\d{5}|971\d{8})",
        ("CS25170", "CS21808", "97120610003"), False
    ),
    (
        "DPS_His_confirm",
        "Batch",
        "批次号",
        r"(?:D\d{8}|\d{6})",
        ("D26111343", "260610"), False
    ),
    (
        "DPS_His_confirm",
        "Product",
        "物料号",
        r"MS\w{6,12}(?:-\d{1,3})?",
        ("MS150400103-21", "MS157014085-13"), False
    ),
    (
        "DPS_His_confirm",
        "work_center",
        "工作中心",
        # 单个大写字母 + 3 位数字（H131 / M151）
        r"[A-Z]\d{3}",
        ("H131", "M151", "N381"), True
    ),
    (
        "DPS_His_confirm",
        "Cost_center",
        "成本中心",
        r"K\d{4}",
        ("K8180", "K8182", "K8161"), True
    ),
    (
        "DPS_His_confirm",
        "Routing",
        "工艺路线号",
        r"500\d{5}",
        ("50007498", "50006652"), False
    ),
    (
        "DPS_His_confirm",
        "user_id",
        "报工人工号",
        r"\d{9}",
        ("152046957", "152847162"), False
    ),
)


class ValueIndex:
    """从值反查字段。

    用法：
        index = ValueIndex.from_semantic(view_defs, db_values)
        hits = index.resolve("CS24090")   # → machine
    """

    def __init__(self, fields: list[ValueField]) -> None:
        self._fields = fields

    @property
    def fields(self) -> list[ValueField]:
        return list(self._fields)

    @classmethod
    def build(
        cls,
        *,
        enum_values: dict[tuple[str, str], list[str]],
    ) -> ValueIndex:
        """构造索引。

        enum_values 形如 {("DPS_His_confirm", "Cell"): ["Porocoat", ...]}，
        由语义层加载时从数据库采样得到（或从 YAML enums 得到）。
        """
        fields: list[ValueField] = []

        # 1) 固定格式规则
        for view, column, display, pattern, samples, lookable in _PATTERN_SPECS:
            fields.append(
                ValueField(
                    view=view,
                    column=column,
                    display_name=display,
                    pattern=re.compile(pattern),
                    samples=samples,
                    lookable=lookable,
                )
            )

        # 2) 枚举值（低基数）
        display_map = {
            "Cell": "生产单元",
            "cell": "生产单元",
            "ops": "工序号",
            "scrap_code": "报废代码",
            "Plant": "工厂",
            "MvT": "移动类型",
            "FY": "财年",
        }
        for (view, column), values in enum_values.items():
            cleaned = [v for v in values if v and v.strip()]
            if not cleaned:
                continue
            fields.append(
                ValueField(
                    view=view,
                    column=column,
                    display_name=display_map.get(column, column),
                    values=frozenset(cleaned),
                    samples=tuple(cleaned[:5]),
                )
            )

        logger.info("value_index_built", fields=len(fields))
        return cls(fields)

    def resolve(self, token: str) -> ValueResolution | None:
        """识别单个值属于哪个字段。无匹配返回 None。"""
        token = token.strip()
        if not token or len(token) < 3:
            return None

        hits = [f for f in self._fields if f.matches(token)]
        if not hits:
            return None

        # 优先级：枚举精确命中 > 格式命中
        enum_hits = [f for f in hits if f.kind == "enum"]
        if enum_hits:
            primary = enum_hits[0]
            return ValueResolution(
                token=token,
                field=primary,
                unique=len(enum_hits) == 1,
                alternatives=enum_hits[1:],
            )

        primary = hits[0]
        return ValueResolution(
            token=token,
            field=primary,
            unique=len(hits) == 1,
            alternatives=hits[1:],
        )

    def resolve_all(self, text: str) -> list[ValueResolution]:
        """从一段自然语言里识别所有能对上的字段值。

        分词策略：先按空白与常见标点切分，再对长 token 做子串枚举匹配
        （处理「CS24090上个月做了多少工单」这种没有空格的写法）。
        """
        results: list[ValueResolution] = []
        seen: set[str] = set()

        tokens = self._tokenize(text)
        for token in tokens:
            if token in seen:
                continue
            res = self.resolve(token)
            if res is not None:
                seen.add(token)
                results.append(res)

        return results

    def _tokenize(self, text: str) -> list[str]:
        """切分候选 token。

        两遍：
          1. 按分隔符切分（空白、中英文标点）
          2. 对每个片段，用枚举值做子串匹配（覆盖无空格的中文连写）
        """
        # 第一遍：分隔符切分
        rough = re.split(r"[\s，。、；：！？,.;:!?()（）\[\]【】\"'“”‘’]+", text)

        tokens: list[str] = []
        for chunk in rough:
            if not chunk:
                continue
            tokens.append(chunk)

            # 第二遍：在片段内找「格式能匹配」的子串（ASCII 值）
            for match in re.finditer(r"[A-Za-z0-9][A-Za-z0-9\-]{2,}", chunk):
                candidate = match.group(0)
                if candidate != chunk:
                    tokens.append(candidate)

        # 第三遍：枚举值做子串匹配（中英文都可能，如「Porocoat」「Hip Stems」）
        lowered = text.lower()
        for f in self._fields:
            if f.kind != "enum":
                continue
            for value in f.values:
                if len(value) >= 3 and value.lower() in lowered and value not in tokens:
                    tokens.append(value)

        return tokens

    def prompt_hint(self, max_fields: int = 12) -> str:
        """生成给模型的字段值说明（放进系统提示词）。

        目的：让模型知道「用户可能直接说值」，并且知道每个值的格式特征。
        """
        enum_fields = [f for f in self._fields if f.kind == "enum" and f.user_facing]
        pattern_fields = [
            f for f in self._fields if f.kind == "pattern" and f.user_facing
        ]

        lines: list[str] = []
        if enum_fields:
            lines.append("可直接引用的字段值（用户可能直接说这些值）：")
            for f in enum_fields[:max_fields]:
                vals = "、".join(f.samples[:6])
                more = f"…（共 {len(f.values)} 个）" if len(f.values) > 6 else ""
                lines.append(f"  - {f.display_name}（{f.view}.{f.column}）：{vals}{more}")

        if pattern_fields:
            lines.append("编码类字段的格式（用户说出形如这样的值时按对应字段过滤）：")
            for f in pattern_fields:
                samples = "、".join(f.samples[:3])
                lines.append(f"  - {f.display_name}（{f.column}）：形如 {samples}")

        return "\n".join(lines)


# 单例（由语义层加载时构造）
_index: ValueIndex | None = None


def get_value_index() -> ValueIndex | None:
    return _index


def set_value_index(index: ValueIndex) -> None:
    global _index
    _index = index
