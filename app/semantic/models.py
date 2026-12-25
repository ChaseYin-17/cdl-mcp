"""语义层数据模型（02 文档）。

这些模型同时用于：
1. 从 YAML 加载（初始种子 / 导入）
2. 存入数据库时的校验
3. 生成提示词
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, Field, field_validator, model_validator

# 视图/字段名里的空格与中文都要允许（如 "Target Q"、"Target_Q"）
ColumnName = Annotated[str, Field(min_length=1, max_length=128)]


class ColumnRole(StrEnum):
    KEY = "key"
    DIMENSION = "dimension"
    MEASURE = "measure"
    TIME = "time"
    STATUS = "status"


class FieldType(StrEnum):
    STRING = "string"
    INT = "int"
    DECIMAL = "decimal"
    DATE = "date"
    DATETIME = "datetime"
    BOOL = "bool"


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class FieldSource(StrEnum):
    PROBED = "实际数据验证"
    INFERRED = "推断"
    CONFIRMED = "业务确认"
    DDL = "DDL注释"


class ColumnDef(BaseModel):
    name: ColumnName
    display_name: str
    description: str = ""
    type: FieldType = FieldType.STRING
    role: ColumnRole = ColumnRole.DIMENSION
    # 物理存储类型与逻辑类型的差异（如数量字段存成 nvarchar）
    storage_type: str | None = None
    sort_as: str | None = None
    enums: dict[str, str] | None = None        # 代码 → 含义
    dirty_values: dict[str, str] | None = None  # 已知脏值 → 含义
    value_range: str | None = None
    sign_convention: str | None = None
    is_empty: bool = False                      # 已知全为 NULL
    confidence: Confidence = Confidence.MEDIUM
    source: str = "推断"

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("column name 不能为空")
        return v


class ViewDef(BaseModel):
    view: str
    display_name: str
    description: str = ""
    grain: str = ""
    owner: str = ""
    source_note: str | None = None
    row_count_at_probe: int | None = None
    time_range_at_probe: str | None = None
    version: int = 1
    columns: list[ColumnDef]

    @model_validator(mode="after")
    def _check_unique_columns(self) -> ViewDef:
        names = [c.name.lower() for c in self.columns]
        if len(names) != len(set(names)):
            dup = {n for n in names if names.count(n) > 1}
            raise ValueError(f"视图 {self.view} 存在重复字段: {dup}")
        return self

    def column(self, name: str) -> ColumnDef | None:
        target = name.lower()
        for col in self.columns:
            if col.name.lower() == target:
                return col
        return None

    @property
    def available_dimensions(self) -> list[str]:
        return [c.name for c in self.columns if c.role == ColumnRole.DIMENSION]


class TimeRange(StrEnum):
    TODAY = "today"
    YESTERDAY = "yesterday"
    LAST_7_DAYS = "last_7_days"
    LAST_30_DAYS = "last_30_days"
    THIS_MONTH = "this_month"
    LAST_MONTH = "last_month"


class DefaultTime(BaseModel):
    column: str
    range: TimeRange = TimeRange.LAST_30_DAYS


class MetricSource(BaseModel):
    view: str
    required_columns: list[str] = Field(default_factory=list)


class MetricDef(BaseModel):
    name: str
    display_name: str
    aliases: list[str] = Field(default_factory=list)
    category: str = ""
    description: str = ""
    formula: str
    # 基于共享的工单级事实 CTE（semantic/metrics/core.yml 的 WO_FACT）
    based_on: str | None = None
    source_view: str | None = None
    unit: str = "number"
    direction: str = "neutral"
    default_time: DefaultTime | None = None
    grain: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)
    unverified: list[str] = Field(default_factory=list)
    pending_business_confirmation: bool = False
    version: int = 1
    probe_verified: bool = False

    @model_validator(mode="after")
    def _must_have_source(self) -> MetricDef:
        if not self.based_on and not self.source_view:
            raise ValueError(f"指标 {self.name} 必须指定 based_on 或 source_view")
        return self


class MetricsFile(BaseModel):
    """metrics/core.yml 的顶层结构。"""

    wo_fact_sql: str | None = Field(default=None, alias="WO_FACT_SQL")
    metrics: list[MetricDef]

    model_config = {"populate_by_name": True}

