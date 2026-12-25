"""Configuration precedence and secret-boundary tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core.config import AppSettings, load_config_file


def test_config_json_is_loaded_and_env_overrides(tmp_path, monkeypatch) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"port": 9123, "rate_limit_per_minute": 77, "auth_mode": "bearer"}))
    monkeypatch.setenv("SAP_MCP_CONFIG", str(cfg))
    monkeypatch.setenv("PORT", "9999")
    monkeypatch.setenv("SAP_MCP_TOKENS", "a:" + "0" * 64)
    settings = AppSettings(_env_file=None)
    assert settings.rate_limit_per_minute == 77
    assert settings.auth_mode == "bearer"
    assert settings.port == 9999  # env wins over config.json


def test_secrets_are_rejected_in_config_json(tmp_path, monkeypatch) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"mssql_password": "leak"}))
    monkeypatch.setenv("SAP_MCP_CONFIG", str(cfg))
    with pytest.raises(ValueError, match="MSSQL_PASSWORD"):
        load_config_file()


def test_missing_config_file_uses_defaults(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("SAP_MCP_CONFIG", str(tmp_path / "missing.json"))
    settings = AppSettings(_env_file=None)
    assert settings.host == "127.0.0.1"
    assert settings.port == 8090
    assert settings.auth_mode == "none"


def test_secret_alias_uppercase_is_rejected_in_config_json(tmp_path, monkeypatch) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"SAP_MCP_TOKENS": "a:" + "0" * 64}))
    monkeypatch.setenv("SAP_MCP_CONFIG", str(cfg))
    with pytest.raises(ValueError, match="sap_mcp_tokens"):
        load_config_file()


def test_secrets_from_env_still_work(tmp_path, monkeypatch) -> None:
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"port": 8090}))
    monkeypatch.setenv("SAP_MCP_CONFIG", str(cfg))
    monkeypatch.setenv("MSSQL_PASSWORD", "pw")
    monkeypatch.setenv("SAP_MCP_TOKENS", "a:" + "0" * 64)
    settings = AppSettings(_env_file=None)
    assert settings.mssql_password.get_secret_value() == "pw"
    assert settings.token_hashes() == {"a": "0" * 64}


def test_auth_mode_only_supports_bearer_or_none() -> None:
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        AppSettings(_env_file=None, auth_mode="mtls")

def test_repo_config_defaults_to_no_auth(monkeypatch) -> None:
    repo_config = Path(__file__).resolve().parents[1] / "config.json"
    monkeypatch.setenv("SAP_MCP_CONFIG", str(repo_config))
    monkeypatch.delenv("AUTH_MODE", raising=False)
    settings = AppSettings(_env_file=None)
    assert settings.auth_mode == "none"


def test_auth_mode_none_allows_non_loopback_host() -> None:
    settings = AppSettings(_env_file=None, host="0.0.0.0", auth_mode="none")
    assert settings.host == "0.0.0.0"
    assert settings.auth_mode == "none"


def test_auth_mode_bearer_requires_valid_tokens(monkeypatch) -> None:
    monkeypatch.delenv("SAP_MCP_TOKENS", raising=False)
    with pytest.raises(ValueError, match="SAP_MCP_TOKENS"):
        AppSettings(_env_file=None, auth_mode="bearer")
    monkeypatch.setenv("SAP_MCP_TOKENS", "a:" + "0" * 64)
    assert AppSettings(_env_file=None, auth_mode="bearer").token_hashes() == {"a": "0" * 64}

def test_conn_str_escapes_password_and_configures_tls() -> None:
    settings = AppSettings(
        _env_file=None,
        mssql_password="p;w}d",
        mssql_server="db.example",
        mssql_encrypt=True,
        mssql_trust_server_certificate=False,
    )
    conn = settings.mssql_conn_str
    assert "SERVER={db.example}" in conn
    assert "PWD={p;w}}d}" in conn
    assert "Encrypt=yes" in conn
    assert "TrustServerCertificate=no" in conn

    trusted = AppSettings(
        _env_file=None,
        mssql_password="pw",
        mssql_trust_server_certificate=True,
    )
    assert "TrustServerCertificate=yes" in trusted.mssql_conn_str
