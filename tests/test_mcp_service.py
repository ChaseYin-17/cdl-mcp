"""End-to-end MCP HTTP service tests (auth, tools, resource, guards)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
from contextlib import asynccontextmanager

import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from app.core.config import AppSettings
from app.sqlgw.executor import ColumnMeta, QueryResult


@pytest.fixture
async def mcp_server(tmp_path, semantic_dir, monkeypatch):
    import app.server as server_mod
    import app.tools as tools_mod

    token = "test-token-123"
    digest = hashlib.sha256(token.encode()).hexdigest()
    settings = AppSettings(
        _env_file=None,
        semantic_dir=semantic_dir,
        build_value_index=False,
        auth_mode="bearer",
        sap_mcp_tokens=f"test-agent:{digest}",
        rate_limit_per_minute=100,
        include_executed_sql=True,
    )

    async def fake_execute_guarded(sql, *, settings, deadline=None):
        return QueryResult(
            columns=[ColumnMeta("Cell", "string"), ColumnMeta("y", "int")],
            rows=[["Porocoat", 1000], ["Shell", 500]],
            total_rows=2,
            truncated=False,
            duration_ms=12,
        )

    async def fake_probe(settings):
        return True, 1

    monkeypatch.setattr(tools_mod, "execute_guarded", fake_execute_guarded)
    monkeypatch.setattr(server_mod, "probe_connection", fake_probe)

    from app.main import create_app

    app = create_app(settings)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}/mcp", token
    finally:
        server.should_exit = True
        await task


@asynccontextmanager
async def _session(url: str, token: str | None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with (
        create_mcp_http_client(headers=headers) as http_client,
        streamable_http_client(url, http_client=http_client) as streams,
        ClientSession(streams[0], streams[1]) as session,
    ):
        await session.initialize()
        yield session


async def test_mcp_tools_resource_and_structured_content(mcp_server) -> None:
    url, token = mcp_server
    async with _session(url, token) as session:
        tools = await session.list_tools()
        names = [t.name for t in tools.tools]
        assert names == ["search_schema", "get_metric", "resolve_values", "run_sql"]
        assert all(t.annotations.read_only_hint for t in tools.tools)

        search = await session.call_tool("search_schema", {"query": "DPS_WIP", "limit": 1})
        assert search.is_error is False
        assert "matches" in search.structured_content

        result = await session.call_tool(
            "run_sql",
            {"sql": "SELECT Cell, COUNT(*) y FROM DPS_His_confirm GROUP BY Cell", "purpose": "t", "max_rows": 1},
        )
        assert result.is_error is False
        payload = result.structured_content
        assert payload["total_rows"] == 2
        assert payload["returned_rows"] == 1
        assert payload["truncated"] is True
        assert len(payload["rows"]) == 1
        assert payload["columns"][0]["name"] == "Cell"

        resources = await session.list_resources()
        assert [str(r.uri) for r in resources.resources] == ["sap://semantic/catalog"]
        catalog = await session.read_resource("sap://semantic/catalog")
        data = json.loads(catalog.contents[0].text)
        assert "SAP 生产数据" in data["prompt"]
        assert "final_answer" not in data["prompt"]
        assert data["views"]


async def test_mcp_guard_errors_are_tool_errors(mcp_server) -> None:
    url, token = mcp_server
    async with _session(url, token) as session:
        base = await session.call_tool("run_sql", {"sql": "SELECT * FROM DPS_His_confirm_base"})
        assert base.is_error is True
        assert "BASE_TABLE_FORBIDDEN" in base.content[0].text

        write = await session.call_tool("run_sql", {"sql": "DELETE FROM DPS_WIP"})
        assert write.is_error is True
        assert "NOT_SELECT" in write.content[0].text


async def test_mcp_auth_required(mcp_server) -> None:
    import httpx

    url, token = mcp_server
    # wrong token / missing token -> 401
    async with httpx.AsyncClient() as client:
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            resp = await client.post(url, headers=headers, json={})
            assert resp.status_code == 401
            assert resp.json()["error"] == "UNAUTHORIZED"

    async with _session(url, token) as session:
        assert [t.name for t in (await session.list_tools()).tools]


async def test_rate_limit_only_counts_tool_calls(mcp_server) -> None:
    """Session handshake / tools-list / resource reads must not consume quota."""
    url, token = mcp_server
    async with _session(url, token) as session:
        await session.list_tools()
        await session.list_resources()
        await session.read_resource("sap://semantic/catalog")
        # fixture rate_limit_per_minute=100; the 100 tool calls below must all pass
        for _ in range(100):
            res = await session.call_tool("search_schema", {"query": "DPS_WIP", "limit": 1})
            assert res.is_error is False
        failed = False
        try:
            await session.call_tool("search_schema", {"query": "DPS_WIP", "limit": 1})
        except Exception:
            failed = True
        assert failed, "第 101 次工具调用应触发 429 限流"

async def test_mcp_accepts_arbitrary_host_header(mcp_server) -> None:
    import httpx

    url, token = mcp_server
    async with httpx.AsyncClient() as client:
        response = await client.post(
            url,
            headers={
                "Host": "sap-mcp.example.internal:8090",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
    assert response.status_code != 421

async def test_health_alias_returns_ok_without_auth(mcp_server) -> None:
    import httpx

    url, _ = mcp_server
    health_url = url.removesuffix("/mcp") + "/-/healthy"
    async with httpx.AsyncClient() as client:
        response = await client.get(health_url)
    assert response.status_code == 200
    assert response.json()["status"] in {"ok", "degraded"}

async def test_health_alias_returns_503_when_sap_down(settings, monkeypatch) -> None:
    import httpx

    import app.server as server_mod
    from app.main import create_app

    async def fake_probe(_settings):
        return False, 3

    monkeypatch.setattr(server_mod, "probe_connection", fake_probe)
    app = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/-/healthy")

    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert response.json()["sap"] is False

async def test_health_probe_is_cached_within_ttl(settings, monkeypatch) -> None:
    import httpx

    import app.server as server_mod
    from app.main import create_app

    calls = {"n": 0}

    async def fake_probe(_settings):
        calls["n"] += 1
        return True, 1

    monkeypatch.setattr(server_mod, "probe_connection", fake_probe)
    app = create_app(settings.model_copy(update={"health_cache_ttl_s": 60.0}))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = await client.get("/-/healthy")
        second = await client.get("/-/healthy")

    assert first.status_code == 200
    assert second.status_code == 200
    assert calls["n"] == 1


async def test_health_probe_is_rate_limited(settings, monkeypatch) -> None:
    import httpx

    import app.server as server_mod
    from app.main import create_app

    calls = {"n": 0}

    async def fake_probe(_settings):
        calls["n"] += 1
        return True, 1

    monkeypatch.setattr(server_mod, "probe_connection", fake_probe)
    app = create_app(
        settings.model_copy(
            update={"health_cache_ttl_s": 0.0, "health_rate_limit_per_minute": 1}
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = await client.get("/-/healthy")
        second = await client.get("/-/healthy")

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json()["status"] == "rate_limited"
    assert second.headers.get("retry-after") == "60"
    assert calls["n"] == 1


def test_large_run_sql_result_uses_compact_text_content() -> None:
    from app.server import _sql_tool_result

    payload = {
        "columns": [{"name": "x", "type": "string"}],
        "rows": [["x" * 70_000]],
        "total_rows": 1,
        "returned_rows": 1,
        "truncated": False,
        "duration_ms": 1,
    }
    result = _sql_tool_result(payload)
    assert result.structured_content == payload
    text = result.content[0].text
    assert "returned_rows" in text
    assert len(text.encode("utf-8")) < 1000
