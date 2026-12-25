"""SAP MCP Service configuration.

Priority (high -> low): init args > environment variables > .env > config.json > defaults.
Non-secret deployment defaults live in ``sapmcp/config.json`` (override path with
``SAP_MCP_CONFIG``). Secrets (``MSSQL_PASSWORD``, ``SAP_MCP_TOKENS``) must stay in
the environment / .env and are rejected if placed in config.json.
"""

from __future__ import annotations

import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_SECRET_FIELDS = {"mssql_password", "sap_mcp_tokens"}
_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config.json"


def config_path() -> Path:
    return Path(os.environ.get("SAP_MCP_CONFIG", str(_DEFAULT_CONFIG_PATH)))


def load_config_file() -> dict[str, Any]:
    """Load non-secret defaults from sapmcp/config.json."""
    path = config_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"配置文件不是合法 JSON：{path}：{exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"配置文件顶层必须是对象：{path}")
    raw_keys = {str(key).strip().lower() for key in raw}
    secret_keys = sorted(_SECRET_FIELDS & raw_keys)
    if secret_keys:
        raise ValueError(
            f"{path} 不允许包含密钥字段 {secret_keys}；"
            "MSSQL_PASSWORD / SAP_MCP_TOKENS 必须通过环境变量或 .env 提供"
        )
    return raw


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            lambda: load_config_file(),
            file_secret_settings,
        )

    service_name: str = "sap-mcp"
    service_version: str = "0.1.0"
    env: str = "dev"
    log_level: str = "INFO"

    host: str = "127.0.0.1"
    port: int = 8090
    mcp_path: str = "/mcp"
    health_path: str = "/health"
    health_cache_ttl_s: float = 5.0
    health_rate_limit_per_minute: int = 120

    # Default none: no token required; protect network exposure at the deployment
    # layer. Enable bearer only when token auth is needed; mTLS/TLS still
    # terminates at the reverse proxy.
    auth_mode: Literal["bearer", "none"] = "none"
    # Optional bearer tokens; only used when auth_mode=bearer.
    # Format: caller_id:sha256hex,caller_id2:sha256hex
    sap_mcp_tokens: str = Field(default="", validation_alias="SAP_MCP_TOKENS")
    rate_limit_per_minute: int = 120
    max_concurrent_queries: int = 3

    mssql_server: str = "127.0.0.1"
    mssql_database: str = "CDL_TestDB"
    mssql_user: str = ""
    mssql_password: SecretStr = SecretStr("")
    mssql_driver: str = "ODBC Driver 18 for SQL Server"
    scope_tables: str = "dbo.DPS_His_confirm,dbo.DPS_WIP,dbo.DPS_Consumables"
    mssql_query_timeout_s: int = 30
    mssql_max_rows: int = 5000
    result_max_bytes: int = 8_000_000
    mssql_pool_max: int = 5
    mssql_concurrency: int = 3
    mssql_encrypt: bool = True
    mssql_trust_server_certificate: bool = False
    include_executed_sql: bool = True

    semantic_dir: Path = Path("./data_semantic")
    business_tz: str = "Asia/Shanghai"
    build_value_index: bool = True

    @property
    def allowed_views(self) -> set[str]:
        names: set[str] = set()
        for item in self.scope_tables.split(","):
            item = item.strip()
            if item:
                names.add(item.split(".")[-1].lower())
        return names

    @staticmethod
    def _odbc_value(value: str) -> str:
        return "{" + value.replace("}", "}}") + "}"

    @property
    def mssql_conn_str(self) -> str:
        return (
            f"DRIVER={self._odbc_value(self.mssql_driver)};"
            f"SERVER={self._odbc_value(self.mssql_server)};"
            f"DATABASE={self._odbc_value(self.mssql_database)};"
            f"UID={self._odbc_value(self.mssql_user)};"
            f"PWD={self._odbc_value(self.mssql_password.get_secret_value())};"
            f"Encrypt={'yes' if self.mssql_encrypt else 'no'};"
            f"TrustServerCertificate={'yes' if self.mssql_trust_server_certificate else 'no'};"
        )

    def token_hashes(self) -> dict[str, str]:
        """Parse SAP_MCP_TOKENS=caller:sha256hex,... into {caller: hash}."""
        out: dict[str, str] = {}
        for item in self.sap_mcp_tokens.split(","):
            item = item.strip()
            if not item or ":" not in item:
                continue
            caller, digest = item.split(":", 1)
            caller = caller.strip()
            digest = digest.strip().lower()
            if caller and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
                out[caller] = digest
        return out

    @model_validator(mode="after")
    def _validate_auth_config(self) -> AppSettings:
        if self.auth_mode == "bearer" and not self.token_hashes():
            raise ValueError(
                "auth_mode=bearer 需要至少一个有效的 SAP_MCP_TOKENS=caller_id:sha256hex"
            )
        return self

    def authenticate_token(self, token: str) -> str | None:
        """Return caller_id when the bearer token matches a configured hash."""
        if not token:
            return None
        import hmac

        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        for caller, expected in self.token_hashes().items():
            if hmac.compare_digest(digest, expected):
                return caller
        return None


@lru_cache
def get_settings() -> AppSettings:
    return AppSettings()
