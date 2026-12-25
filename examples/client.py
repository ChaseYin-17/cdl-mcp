"""Example: any agent/client can call the SAP MCP service over Streamable HTTP.

Usage:
    export SAP_MCP_URL=http://127.0.0.1:8090/mcp
    # Optional only when the service runs with auth_mode=bearer:
    # export SAP_MCP_TOKEN=<plain token>
    uv run python examples/client.py "SELECT TOP 5 WO FROM DPS_WIP"
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client


async def main(sql: str) -> None:
    url = os.environ.get("SAP_MCP_URL", "http://127.0.0.1:8090/mcp")
    headers = {"X-Request-Id": "example-agent"}
    token = os.environ.get("SAP_MCP_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"

    async with (
        create_mcp_http_client(headers=headers) as http_client,
        streamable_http_client(url, http_client=http_client) as streams,
        ClientSession(streams[0], streams[1]) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()
        print("tools:", [t.name for t in tools.tools])

        schema = await session.call_tool(
            "search_schema", {"query": "DPS_WIP", "limit": 1}
        )
        print("schema:", json.dumps(schema.structured_content, ensure_ascii=False)[:300])

        catalog = await session.read_resource("sap://semantic/catalog")
        print("catalog prompt prefix:", catalog.contents[0].text[:80].replace("\n", " | "))

        result = await session.call_tool(
            "run_sql", {"sql": sql, "purpose": "example agent query", "max_rows": 20}
        )
        print("is_error:", result.is_error)
        if result.structured_content is not None:
            print(json.dumps(result.structured_content, ensure_ascii=False, indent=2))
        else:
            print(result.content[0].text if result.content else "no content")


if __name__ == "__main__":
    query = sys.argv[1] if len(sys.argv) > 1 else "SELECT TOP 5 WO FROM DPS_WIP"
    asyncio.run(main(query))
