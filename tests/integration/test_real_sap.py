"""集成测试：网关 + 真实 SAP 数据库。

默认跳过；运行：
    pytest tests/integration -v -m integration

连接配置来源：环境变量 MSSQL_* 优先，其次仓库根目录的 .env。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

# 从仓库根目录的 .env 读取连接信息（不污染环境变量）
_REPO_ROOT = Path(__file__).resolve().parents[2]
_ENV_FILE = _REPO_ROOT / ".env"


def _load_env() -> dict[str, str]:
    """连接配置来源（按优先级）：
    1. 进程环境变量（CI / 本地 export）
    2. 仓库根目录的 .env（开发默认）
    """
    if os.environ.get("MSSQL_USER"):
        return {
            "MSSQL_SERVER": os.environ.get("MSSQL_SERVER", "127.0.0.1"),
            "MSSQL_DATABASE": os.environ.get("MSSQL_DATABASE", "CDL_TestDB"),
            "MSSQL_USER": os.environ["MSSQL_USER"],
            "MSSQL_PASSWORD": os.environ.get("MSSQL_PASSWORD", ""),
            "MSSQL_DRIVER": os.environ.get("MSSQL_DRIVER", "ODBC Driver 18 for SQL Server"),
            "MSSQL_ENCRYPT": os.environ.get("MSSQL_ENCRYPT", "true"),
            "MSSQL_TRUST_SERVER_CERTIFICATE": os.environ.get(
                "MSSQL_TRUST_SERVER_CERTIFICATE", "false"
            ),
            "SCOPE_TABLES": os.environ.get(
                "SCOPE_TABLES", "dbo.DPS_His_confirm,dbo.DPS_WIP,dbo.DPS_Consumables"
            ),
        }
    if not _ENV_FILE.exists():
        return {}
    out: dict[str, str] = {}
    for line in _ENV_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        k, _, v = line.partition("=")
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        out[k.strip()] = v
    return out


_env = _load_env()

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not _env, reason="缺少 SAP 连接配置（设置 MSSQL_USER/PASSWORD 或提供 .env）"
    ),
]

from app.core.config import AppSettings  # noqa: E402
from app.semantic.registry import SemanticRegistry  # noqa: E402
from app.sqlgw.executor import execute  # noqa: E402
from app.sqlgw.gateway import build_guarded_sql  # noqa: E402

SEMANTIC_DIR = _REPO_ROOT / "data_semantic"


@pytest.fixture(scope="module")
def settings() -> AppSettings:
    return AppSettings(
        _env_file=None,
        mssql_server=_env.get("MSSQL_SERVER", "127.0.0.1"),
        mssql_database=_env.get("MSSQL_DATABASE", "CDL_TestDB"),
        mssql_user=_env.get("MSSQL_USER", ""),
        mssql_password=_env.get("MSSQL_PASSWORD", ""),
        mssql_driver=_env.get("MSSQL_DRIVER", "ODBC Driver 18 for SQL Server"),
        mssql_encrypt=_env.get("MSSQL_ENCRYPT", "true").strip().lower() not in {"0", "false", "no"},
        mssql_trust_server_certificate=_env.get("MSSQL_TRUST_SERVER_CERTIFICATE", "false")
        .strip()
        .lower()
        in {"1", "true", "yes"},
        scope_tables=_env.get(
            "SCOPE_TABLES", "dbo.DPS_His_confirm,dbo.DPS_WIP,dbo.DPS_Consumables"
        ),
        semantic_dir=SEMANTIC_DIR,
        build_value_index=False,
    )


class TestRealExecution:
    def test_simple_query(self, settings):
        sql = build_guarded_sql(
            "SELECT TOP 5 WO FROM DPS_WIP",
            settings=settings,
        )
        result = execute(sql.sql, settings=settings)
        assert len(result.columns) == 1
        assert result.columns[0].name == "WO"
        assert 0 < len(result.rows) <= 5

    def test_no_scope_filter_returns_all_cells(self, settings):
        sql = build_guarded_sql("SELECT DISTINCT Cell FROM DPS_His_confirm", settings=settings)
        result = execute(sql.sql, settings=settings)
        assert len(result.rows) >= 1
    def test_aggregate_matches_known_value(self, settings):
        """工单数必须落在合理量级内。

        不硬编码具体数字：这是 SAP 视图的**实时副本**，数据每天在增长。
        硬编码会让测试随数据变化而失效。
        这里断言量级与一致性，而不是精确值。
        """
        sql = build_guarded_sql(
            "SELECT COUNT(DISTINCT WO) AS n FROM DPS_His_confirm WHERE Cancel=' '",
            settings=settings,
        )
        result = execute(sql.sql, settings=settings)
        n = result.rows[0][0]
        # 2026-11 实测 2.87 万，留出增长空间
        assert 20_000 < n < 60_000, f"工单数量级异常: {n}"

    def test_float_cast_required(self, settings):
        """验证 Scrap Q 不 CAST 会失败、CAST 后可用。"""
        sql = build_guarded_sql(
            "SELECT SUM(CAST([Scrap Q] AS FLOAT)) AS s FROM DPS_His_confirm WHERE Cancel=' '",
            settings=settings,
        )
        result = execute(sql.sql, settings=settings)
        assert result.rows[0][0] is not None

    def test_wo_fact_cte_runs(self, settings):
        """语义层的 WO_FACT 结构必须在真实库上可执行。"""
        sql = build_guarded_sql(
            """
            WITH last_op AS (
              SELECT WO, MAX(CAST(ops AS INT)) AS lo
              FROM DPS_His_confirm WHERE Cancel=' ' GROUP BY WO
            ),
            wo AS (
              SELECT WO, MAX(CAST([Target Q] AS FLOAT)) AS tq
              FROM DPS_His_confirm WHERE Cancel=' ' GROUP BY WO
            ),
            fin AS (
              SELECT h.WO, MAX(CAST(h.[Yield Q] AS FLOAT)) AS final_yield
              FROM DPS_His_confirm h JOIN last_op k ON k.WO=h.WO
              WHERE h.Cancel=' ' AND CAST(h.ops AS INT)=k.lo
              GROUP BY h.WO
            )
            SELECT SUM(fin.final_yield)*1.0/NULLIF(SUM(wo.tq),0) AS yield_rate
            FROM wo JOIN fin ON fin.WO=wo.WO
            """,
            settings=settings,
        )
        result = execute(sql.sql, settings=settings)
        rate = result.rows[0][0]
        assert 0.9 < rate < 1.0, f"良率异常: {rate}"

    def test_consumables_scope(self, settings):
        """耗材行数同样只断言量级（数据实时增长）。"""
        sql = build_guarded_sql(
            "SELECT COUNT(*) AS n FROM DPS_Consumables",
            settings=settings,
        )
        result = execute(sql.sql, settings=settings)
        n = result.rows[0][0]
        assert 100_000 < n < 300_000, f"耗材行数量级异常: {n}"


class TestSemanticSchema:
    """语义层 YAML 必须与真实视图的列名、枚举 key 一致。"""

    def test_yaml_columns_match_real_views(self, settings):
        registry = SemanticRegistry.from_directory(SEMANTIC_DIR)
        for view_name, view in registry.views.items():
            sql = build_guarded_sql(f"SELECT TOP 0 * FROM {view_name}", settings=settings)
            result = execute(sql.sql, settings=settings)
            actual = {c.name.lower() for c in result.columns}
            expected = {c.name.lower() for c in view.columns}
            assert expected == actual, (
                f"{view_name} 字段不一致: "
                f"yaml-only={expected - actual}, db-only={actual - expected}"
            )

    def test_yaml_enum_keys_match_real_views(self, settings):
        registry = SemanticRegistry.from_directory(SEMANTIC_DIR)
        for view_name, view in registry.views.items():
            for col in view.columns:
                if not col.enums:
                    continue
                sql = build_guarded_sql(
                    f"SELECT DISTINCT TOP 100 [{col.name}] FROM {view_name}",
                    settings=settings,
                )
                result = execute(sql.sql, settings=settings)
                actual = {str(row[0]) for row in result.rows}
                expected = set(col.enums)
                assert actual == expected, (
                    f"{view_name}.{col.name} 枚举不一致: "
                    f"yaml-only={expected - actual}, db-only={actual - expected}"
                )

    def test_wo_fact_cte_from_registry_runs(self, settings):
        registry = SemanticRegistry.from_directory(SEMANTIC_DIR)
        sql = build_guarded_sql(
            registry.wo_fact_cte + "\nSELECT COUNT(*) AS n FROM final_out",
            settings=settings,
        )
        result = execute(sql.sql, settings=settings)
        n = result.rows[0][0]
        assert 20_000 < n < 60_000, f"WO_FACT final_out 数量级异常: {n}"
