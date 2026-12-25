"""SAP 查询执行器（01 §4.4）。

约束：
- 只读账号 + READ UNCOMMITTED + autocommit（避免连接池挂起事务）
- 15s 查询超时
- 同步 pyodbc，调用方必须通过 concurrency.run_sql_blocking 在线程池执行
- 不在这里做权限判断（网关已做）
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import pyodbc

from app.core.config import AppSettings
from app.core.errors import AppError, ErrorCode
from app.core.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class ColumnMeta:
    name: str
    type: str


@dataclass
class QueryResult:
    columns: list[ColumnMeta]
    rows: list[list[Any]]
    total_rows: int
    truncated: bool
    duration_ms: int


class MssqlPool:
    """pyodbc 连接池。

    pyodbc 没有内置池，这里用简单的 LIFO 列表。
    连接被放在线程池中复用，所有操作都是同步阻塞的。

    必须在锁内操作 `_pool`：`acquire()` 在多个工作线程上并发调用，
    旧实现的「先 len() 检查再 append()」不是原子操作，高并发时
    两个线程可以同时通过检查，池会超过 `_max`，反而多占 SAP 连接。
    """

    def __init__(self, settings: AppSettings) -> None:
        self._settings = settings
        self._pool: list[pyodbc.Connection] = []
        self._max = max(1, settings.mssql_pool_max)
        self._open = 0
        self._cond = threading.Condition()

    def _connect(self) -> pyodbc.Connection:
        try:
            conn = pyodbc.connect(
                self._settings.mssql_conn_str,
                autocommit=True,  # D28：避免在连接池里挂起未结束事务
                timeout=10,
            )
        except pyodbc.Error as exc:
            # 连接失败（驱动缺失/网络/权限）要翻译成业务错误，
            # 否则会以裸 pyodbc.Error 冒到工具/SSE 层变成 INTERNAL_ERROR/TOOL_ERROR
            raise _translate_error(str(exc)) from exc
        # 只读会话（纵深防御；账号本身也是只读的）
        try:
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ UNCOMMITTED")
        except pyodbc.Error:
            logger.warning("set_isolation_failed")
        return conn

    def _borrow(self) -> tuple[pyodbc.Connection, bool]:
        """取一个连接；返回 (conn, 是否复用)。活跃+空闲总数不超过 _max。"""
        with self._cond:
            while True:
                if self._pool:
                    return self._pool.pop(), True
                if self._open < self._max:
                    self._open += 1
                    break
                self._cond.wait()
        try:
            conn = self._connect()
        except BaseException:
            with self._cond:
                self._open -= 1
                self._cond.notify()
            raise
        return conn, False

    def _give_back(self, conn: pyodbc.Connection) -> None:
        """归还连接；池满则关闭并释放连接名额。"""
        with self._cond:
            if len(self._pool) < self._max:
                self._pool.append(conn)
                self._cond.notify()
                return
            self._open -= 1
            self._cond.notify()
        with contextlib.suppress(Exception):
            conn.close()

    @contextmanager
    def acquire(self):
        conn, reused = self._borrow()
        try:
            yield conn
        except BaseException:
            # 出错的连接不放回池里，并释放连接名额
            with contextlib.suppress(Exception):
                conn.close()
            with self._cond:
                self._open -= 1
                self._cond.notify()
            raise
        else:
            self._give_back(conn)
        finally:
            if not reused:
                logger.debug("mssql_connection_opened")

    def close_all(self) -> None:
        with self._cond:
            pool, self._pool = self._pool, []
            self._open = max(0, self._open - len(pool))
            self._cond.notify_all()
        for conn in pool:
            with contextlib.suppress(Exception):
                conn.close()


_pool: MssqlPool | None = None


def init_pool(settings: AppSettings) -> None:
    global _pool
    _pool = MssqlPool(settings)


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close_all()
    _pool = None


def _get_pool(settings: AppSettings) -> MssqlPool:
    global _pool
    if _pool is None:
        _pool = MssqlPool(settings)
    return _pool


def _pyodbc_type_name(type_code: int) -> str:
    """把 ODBC SQL 类型码映射成前端友好类型。

    只用 pyodbc 确实导出的常量（不同版本/平台差异较大）；
    日期时间统一归为 datetime/date，由值的实际类型进一步区分的场景很少，
    MVP 用 datetime 一个类型即可。
    """
    mapping = {
        pyodbc.SQL_INTEGER: "int",
        pyodbc.SQL_BIGINT: "int",
        pyodbc.SQL_SMALLINT: "int",
        pyodbc.SQL_TINYINT: "int",
        pyodbc.SQL_DECIMAL: "decimal",
        pyodbc.SQL_NUMERIC: "decimal",
        pyodbc.SQL_FLOAT: "decimal",
        pyodbc.SQL_REAL: "decimal",
        pyodbc.SQL_DOUBLE: "decimal",
        pyodbc.SQL_BIT: "bool",
    }
    if type_code in mapping:
        return mapping[type_code]
    # ODBC 标准：SQL_TYPE_DATE=91, SQL_TYPE_TIME=92, SQL_TYPE_TIMESTAMP=93
    if type_code in (91, 92, 93):
        return "datetime"
    if type_code in (1, 12, -1, -8, -9, -10):  # CHAR/VARCHAR/WCHAR/NVARCHAR
        return "string"
    return "string"


def _json_safe(value: Any) -> Any:
    """把 pyodbc 返回的值转成可 JSON 序列化的形式。"""
    import datetime as dt
    import decimal

    if value is None:
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, decimal.Decimal):
        # 整数（数量/计数）保持精确；小数转 float 供前端图表直接使用
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    if isinstance(value, dt.datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, dt.time):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return str(value)


def execute(
    sql: str,
    *,
    settings: AppSettings,
    params: Sequence[Any] | None = None,
    preview_rows: int | None = None,
) -> QueryResult:
    """执行已通过网关校验的 SQL（同步阻塞，必须在线程池调用）。

    返回的 ``rows`` 默认取全量（上限即网关注入的 ``mssql_max_rows``），
    由调用方按用途再裁剪预览行；``preview_rows`` 显式传入时才限制取回行数
    （健康探测/值采样等内部查询用）。
    """
    pool = _get_pool(settings)
    started = time.monotonic()
    limit = preview_rows if preview_rows is not None else settings.mssql_max_rows

    with pool.acquire() as conn:
        try:
            # 查询超时设在连接上：pyodbc 5.x 的 Cursor 没有 timeout 属性
            # （写在那里会被静默忽略，慢查询就无上限地跑）。
            conn.timeout = settings.mssql_query_timeout_s
        except Exception as exc:  # noqa: BLE001 — 驱动差异，但失败必须留痕
            logger.warning(
                "query_timeout_unavailable",
                error=str(exc)[:120],
                hint="这个驱动不支持设置查询超时，慢查询会一直跑到预算耗尽",
            )
        cursor = conn.cursor()

        try:
            cursor.execute(sql, *(params or ()))
        except pyodbc.Error as exc:
            elapsed = int((time.monotonic() - started) * 1000)
            msg = str(exc)
            logger.warning("sql_execute_failed", error=msg[:300], duration_ms=elapsed)
            raise _translate_error(msg) from exc

        columns = [
            ColumnMeta(name=col[0], type=_pyodbc_type_name(col[1]))
            for col in (cursor.description or [])
        ]

        rows: list[list[Any]] = []
        total = 0
        truncated = False
        try:
            for record in cursor:
                total += 1
                if len(rows) < limit:
                    rows.append([_json_safe(v) for v in record])
        except pyodbc.Error as exc:
            raise _translate_error(str(exc)) from exc

        duration = int((time.monotonic() - started) * 1000)
        # `>=` 而不是 `>`：网关注入的是 TOP(max_rows)，执行器最多只能看到
        # max_rows 行，**无法区分**「恰好这么多」与「还有更多被截」。
        # 两种错法里，误报截断（提示用户用 COUNT(*) 精算）只是多一句提示；
        # 漏报截断（说完整但其实缺数据）会让用户拿着不全的数据下结论。
        # 所以这里故意选保守侧。
        if total >= settings.mssql_max_rows:
            truncated = True

        logger.info(
            "sql_execute_ok",
            duration_ms=duration,
            total_rows=total,
            returned=len(rows),
            truncated=truncated,
        )
        return QueryResult(
            columns=columns,
            rows=rows,
            total_rows=total,
            truncated=truncated,
            duration_ms=duration,
        )


def _translate_error(message: str) -> AppError:
    lowered = message.lower()
    if "timeout" in lowered or "超时" in message:
        return AppError(ErrorCode.SQL_TIMEOUT, "查询超时，请缩小时间范围或减少维度")
    if "permission" in lowered or "拒绝" in message:
        return AppError(ErrorCode.SQL_BLOCKED, "数据库拒绝了该查询的权限")
    return AppError(ErrorCode.SQL_ERROR, "查询执行失败")
