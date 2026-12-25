"""Auth mode middleware behavior."""

from __future__ import annotations

import httpx
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.server import BearerAuthMiddleware


async def test_auth_mode_none_passes_client_without_token(settings) -> None:
    async def ok(_request):
        return JSONResponse({"ok": True})

    inner = Starlette(routes=[Route("/mcp", ok, methods=["POST"])])
    app = BearerAuthMiddleware(inner, settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/mcp", json={})

    assert response.status_code == 200

async def test_auth_mode_none_rate_limits_per_session(settings) -> None:
    limited = settings.model_copy(update={"rate_limit_per_minute": 1})

    async def ok(_request):
        return JSONResponse({"ok": True})

    inner = Starlette(routes=[Route("/mcp", ok, methods=["POST"])])
    app = BearerAuthMiddleware(inner, limited)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = await client.post("/mcp", json=body, headers={"mcp-session-id": "s1"})
        second = await client.post("/mcp", json=body, headers={"mcp-session-id": "s1"})
        other = await client.post("/mcp", json=body, headers={"mcp-session-id": "s2"})

    assert first.status_code == 200
    assert second.status_code == 429
    assert other.status_code == 200

async def test_auth_mode_none_rejects_oversized_body(settings) -> None:
    async def ok(_request):
        return JSONResponse({"ok": True})

    inner = Starlette(routes=[Route("/mcp", ok, methods=["POST"])])
    app = BearerAuthMiddleware(inner, settings, max_request_body_size=10)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/mcp", json={"x": "1234567890"})

    assert response.status_code == 413
    assert response.json()["error"] == "REQUEST_TOO_LARGE"
