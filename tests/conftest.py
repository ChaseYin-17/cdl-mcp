"""Shared fixtures for the standalone SAP MCP service tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.config import AppSettings
from app.semantic.registry import SemanticRegistry

ROOT = Path(__file__).resolve().parents[1]
SEMANTIC_DIR = ROOT / "data_semantic"


@pytest.fixture(scope="session")
def semantic_dir() -> Path:
    assert SEMANTIC_DIR.exists(), f"semantic dir missing: {SEMANTIC_DIR}"
    return SEMANTIC_DIR


@pytest.fixture
def settings(tmp_path: Path, semantic_dir: Path) -> AppSettings:
    return AppSettings(
        _env_file=None,
        semantic_dir=semantic_dir,
        mssql_database="CDL_TestDB",
        scope_tables="dbo.DPS_His_confirm,dbo.DPS_WIP,dbo.DPS_Consumables",
        mssql_max_rows=5000,
        mssql_query_timeout_s=15,
        build_value_index=False,
        auth_mode="none",
    )


@pytest.fixture
def semantic(semantic_dir: Path) -> SemanticRegistry:
    return SemanticRegistry.from_directory(semantic_dir)


@pytest.fixture
def registry(semantic_dir: Path) -> SemanticRegistry:
    return SemanticRegistry.from_directory(semantic_dir)


@pytest.fixture
def semantic_dir_all(semantic_dir: Path) -> Path:
    return semantic_dir
