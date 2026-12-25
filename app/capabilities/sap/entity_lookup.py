"""实体值反查：确认用户说的编码在库里**真的存在**（02 §3.1 / 01 §4.5）。

为什么需要：`resolve_values` 只按格式规则判断「CS24090 像设备号」，它不知道
`CS24090` 在库里有没有。格式对但值不存在时，SQL 会静默返回 0 行，模型很可能
把这个 0 当成业务结论写进回答。

两条硬约束（来自生产库实测）：

  1. **只查语义层显式声明的字段**，不对任意列做反查。
  2. **必须有缓存 + 超时**。实测生产库 `TOP (1)` 全扫耗时：

       DPS_His_confirm.user_id        1,530 ms
       DPS_WIP.WO                     1,302 ms
       DPS_His_confirm.machine        1,201 ms
       DPS_His_confirm.Product          517 ms
       DPS_Consumables.Material         214 ms
       DPS_His_confirm.Cell              95 ms

     "值存在"与"值不存在"耗时几乎相同——这四张视图上没有可用索引，`TOP(1)`
     不会提前结束。所以不做批量预载，只对**模型实际提到的值**查一次，并缓存。

超时/权限失败一律返回「未能确认」，不阻断流程：反查是锦上添花，不能成为
查询链路的单点故障。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from app.core.logging import get_logger

logger = get_logger(__name__)

# 进程内缓存：(view, column, value) → (exists, 记录时间)
# 实体值集合变化很慢（工单号只增不减，设备/车间几乎不变），10 分钟足够。
_CACHE_TTL_S = 600
_CACHE_MAX = 500
_cache: dict[tuple[str, str, str], tuple[bool, float]] = {}
_cache_lock = threading.Lock()

@dataclass(frozen=True)
class EntityCheck:
    """一次反查的结论。``confirmed=False`` 表示「没查到 / 没查成」，不代表不存在。"""

    value: str
    view: str
    column: str
    exists: bool | None = None  # True/False；None = 没能确认
    elapsed_ms: int = 0

    @property
    def confirmed(self) -> bool:
        return self.exists is not None

    @property
    def definitely_missing(self) -> bool:
        return self.exists is False

    def hint(self) -> str:
        if self.exists is True:
            return ""
        if self.exists is False:
            return f"「{self.value}」在 {self.view}.{self.column} 中不存在，直接等值过滤会返回 0 行"
        return f"未能确认「{self.value}」是否存在于 {self.view}.{self.column}（反查超时或无权限）"


def _cache_get(key: tuple[str, str, str]) -> bool | None:
    with _cache_lock:
        entry = _cache.get(key)
    if entry is None:
        return None
    exists, stamp = entry
    if time.monotonic() - stamp > _CACHE_TTL_S:
        with _cache_lock:
            _cache.pop(key, None)
        return None
    return exists


def _cache_put(key: tuple[str, str, str], exists: bool) -> None:
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX:
            # 简单丢弃最早写入的一批，不做 LRU（这点量不值得）
            for old in list(_cache)[: _CACHE_MAX // 5]:
                _cache.pop(old, None)
        _cache[key] = (exists, time.monotonic())


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _quote(name: str) -> str:
    return f"[{name.replace(']', ']]')}]"


def check_entity(
    *,
    settings,
    view: str,
    column: str,
    value: str,
    lookable: bool = True,
) -> EntityCheck:
    """在 ``view.column`` 里确认 ``value`` 是否存在。绝不抛异常。

    ``lookable=False`` 用于语义层没声明为 lookup 字段的列：直接返回未确认，
    不给任意列开反查的口子。
    """
    normalized = (value or "").strip()
    if not lookable or not normalized or len(normalized) > 128:
        return EntityCheck(normalized, view, column, exists=None)

    key = (view.lower(), column.lower(), normalized)
    cached = _cache_get(key)
    if cached is not None:
        return EntityCheck(normalized, view, column, exists=cached)

    # 延迟导入：语义层/工具模块不该在导入期就拉 pyodbc 连接池
    from app.sqlgw import executor

    started = time.perf_counter()
    try:
        # 参数化 + TOP(1)：只判断存在性，不回传任何业务行
        result = executor.execute(
            f"SELECT TOP (1) 1 AS hit FROM {_quote(view)} WHERE {_quote(column)} = ?",
            settings=settings,
            params=[normalized],
            preview_rows=1,
        )
        exists = result.total_rows > 0
    except Exception as exc:  # noqa: BLE001 — 反查失败不能影响主流程
        logger.info(
            "entity_lookup_failed",
            view=view,
            column=column,
            error=str(exc)[:120],
        )
        return EntityCheck(
            normalized, view, column, exists=None,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )

    elapsed = int((time.perf_counter() - started) * 1000)
    _cache_put(key, exists)
    return EntityCheck(normalized, view, column, exists=exists, elapsed_ms=elapsed)


__all__ = ["EntityCheck", "check_entity", "clear_cache"]
