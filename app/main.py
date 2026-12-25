"""SAP MCP service entrypoint: Starlette app with MCP + auth middleware."""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager, suppress

from mcp.server.transport_security import TransportSecuritySettings

from app.core.concurrency import init_sql_limiter, init_thread_limiter
from app.core.config import AppSettings, get_settings
from app.core.logging import configure_logging, get_logger
from app.semantic.registry import load_registry
from app.server import BearerAuthMiddleware, build_mcp_server
from app.sqlgw import executor

logger = get_logger(__name__)


async def _build_value_index(settings: AppSettings) -> None:
    from app.capabilities.sap.query import sample_enum_values
    from app.semantic.values import ValueIndex, set_value_index

    enum_specs = [
        ("DPS_His_confirm", "Cell", 50),
        ("DPS_His_confirm", "ops", 100),
        ("DPS_His_confirm", "scrap_code", 30),
        ("DPS_His_confirm", "Plant", 20),
        ("DPS_Consumables", "MvT", 20),
        ("DPS_Consumables", "FY", 20),
    ]
    # Bound startup sampling so a slow/throttled SAP does not hold a 120s query
    # per field in the background while user requests are arriving.
    sample_settings = settings.model_copy(
        update={"mssql_query_timeout_s": max(5, min(settings.mssql_query_timeout_s, 15))}
    )
    try:
        enum_values = await sample_enum_values(sample_settings, enum_specs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("value_index_skipped", error=str(exc)[:150])
        return
    total = sum(len(v) for v in enum_values.values())
    if total == 0:
        logger.warning("value_index_empty")
    set_value_index(ValueIndex.build(enum_values=enum_values))
    logger.info("value_index_ready", enum_values=total, sources=len(enum_values))


def create_app(settings: AppSettings | None = None):
    settings = settings or get_settings()
    configure_logging(settings.log_level)
    init_sql_limiter(settings)
    registry = load_registry(settings.semantic_dir, allowed_views=settings.allowed_views)
    server = build_mcp_server(settings, registry)

    max_request_body_size = max(4_194_304, settings.result_max_bytes * 2)
    inner = server.streamable_http_app(
        streamable_http_path=settings.mcp_path,
        host=settings.host,
        max_request_body_size=max_request_body_size,
        # Host restriction is intentionally off: clients may use a hostname,
        # LAN IP, or reverse proxy Host header without getting 421.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    # Wrap the SDK's Starlette lifespan so the optional value-index task runs
    # alongside the MCP session manager instead of replacing its lifespan.
    original_lifespan = inner.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        init_thread_limiter(40)
        executor.init_pool(settings)
        task = None
        if settings.build_value_index:
            task = asyncio.create_task(_build_value_index(settings))
        try:
            async with original_lifespan(app):
                yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            executor.close_pool()

    inner.router.lifespan_context = lifespan
    return BearerAuthMiddleware(inner, settings, max_request_body_size=max_request_body_size)


app = None
if os.environ.get("SAPMCP_SKIP_APP_INIT") != "1":
    app = create_app()
