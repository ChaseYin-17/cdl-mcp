# SAP MCP Service

Standalone read-only SAP data capability exposed over MCP Streamable HTTP.
Any agent/client can use it; no application JWT, session, database, or
evidence structure is required.

## Endpoints

- `POST /mcp` — MCP Streamable HTTP endpoint (no token required by default)
- `GET /health` — health probe (200 when SAP is reachable, 503 when degraded)
- `GET /-/healthy` — health probe alias for platform/Docker/K8s checks (200 / 503)
  Health probes are cached for `HEALTH_CACHE_TTL_S` (default 5s) and rate-limited
  per client by `HEALTH_RATE_LIMIT_PER_MINUTE` (default 120).

Tools (strict allowlist):
`search_schema`, `get_metric`, `resolve_values`, `run_sql`.

Resource: `sap://semantic/catalog` (versioned semantic catalog + prompt fragment).

## Run

```bash
cd sapmcp
cp .env.example .env   # put MSSQL_PASSWORD (auth_mode defaults to none, no token needed)
# non-secret defaults are in sapmcp/config.json (edit host/port/MSSQL_* etc.)
uv sync
uv run uvicorn app.main:app --host 127.0.0.1 --port 8090
```

Configuration precedence: environment > `.env` > `config.json` > defaults.
Set `SAP_MCP_CONFIG=/path/to/config.json` to use another config file.
Secrets (`MSSQL_PASSWORD`, and optional `SAP_MCP_TOKENS`) must stay in env/.env and
are rejected by `config.json`; non-secret values (`host`, `port`, MSSQL server/user,
timeouts, limits, semantic dir, rate limit, etc.) live in `config.json`.

`auth_mode` defaults to `none`: clients connect with only the MCP URL and no token.
The service binds `127.0.0.1` by default, but `HOST` may be changed for cross-host
access; put firewall ACL/TLS/mTLS in front when exposing it. The MCP SDK's Host/Origin
DNS-rebinding validation is disabled so arbitrary hostnames, LAN IPs, or reverse-proxy
Host headers do not return 421. When token auth is needed,
set `AUTH_MODE=bearer` and configure at least one valid
`SAP_MCP_TOKENS=caller_id:sha256hex,...` entry (bearer mode refuses to start without
one), and put TLS/mTLS at a reverse proxy that preserves `Authorization` and
`X-Request-Id` and disables buffering for `/mcp`. On Windows, register the service with NSSM:

```powershell
nssm install SapMcp C:\FactoryAgent\sapmcp\.venv\Scripts\uvicorn.exe "app.main:app --host 127.0.0.1 --port 8090 --workers 1"
nssm set SapMcp AppDirectory C:\FactoryAgent\sapmcp
nssm set SapMcp AppEnvironmentExtra MSSQL_PASSWORD=***
# Only when AUTH_MODE=bearer: add SAP_MCP_TOKENS=my-agent:<sha256hex>
nssm start SapMcp
```

Or register/update the service with the helper script (it self-elevates):

```powershell
cd C:\Services\sapmcp
.\scripts\register_nssm.ps1
```

The script logs to `install.log`, reads `MSSQL_PASSWORD` (and optional
`SAP_MCP_TOKENS`) from the process environment or `.env`, registers `SapMcp`
using `.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8090 --workers 1`,
writes stdout/stderr to `service.log`, restarts the service, and checks
`SERVICE_RUNNING`. Edit `$nssm`, `$svc`, `$dir`, `$listenHost`, or `$port` at the
top of the script if the server layout differs.

`config.json` defaults to `SEMANTIC_DIR=./data_semantic`. SQL Server TLS is
controlled by `MSSQL_ENCRYPT` (default true) and `MSSQL_TRUST_SERVER_CERTIFICATE`
(default false; set true only for local self-signed test instances). Bind to `127.0.0.1` for
same-host use; for cross-host agents bind an internal address and put TLS/mTLS +
firewall ACL in front of the service. If you enable `auth_mode=bearer`, rotate
`SAP_MCP_TOKENS` by keeping multiple `caller_id:sha256hex` entries and removing old
ones after clients switch.

## Other agents: how to connect

1. Configure your MCP client with Streamable HTTP:
   - URL: `http://<sap-mcp-host>:8090/mcp` (default local URL: `http://127.0.0.1:8090/mcp`)
   - No authentication header is required by default (`auth_mode=none`)
   - Optional: `X-Request-Id: <your-run-id>` (echoed by service and logged)
   - If the operator enabled `auth_mode=bearer`, add `Authorization: Bearer <token>`.
2. Connect with any MCP SDK (Python example: [`examples/client.py`](examples/client.py)):

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

headers = {"X-Request-Id": run_id}
# Only when the service runs with auth_mode=bearer:
# headers["Authorization"] = f"Bearer {token}"
async with (
    create_mcp_http_client(headers=headers) as http,
    streamable_http_client(url, http_client=http) as streams,
    ClientSession(streams[0], streams[1]) as session,
):
    await session.initialize()
    tools = await session.list_tools()                 # 4 tools
    schema = await session.call_tool("search_schema", {"query": "DPS_WIP", "limit": 1})
    catalog = await session.read_resource("sap://semantic/catalog")
    result = await session.call_tool("run_sql", {
        "sql": "SELECT TOP 5 WO FROM DPS_WIP",
        "purpose": "example agent query",
        "max_rows": 20,
    })
```

### Tool result contract

- Success: `CallToolResult.structured_content` is the primary JSON payload.
  For small results the same JSON text is also in `content[0].text`; large
  `run_sql` results put a compact summary in `content[0].text` and full rows only
  in `structured_content` to avoid duplicating the payload.
- `run_sql` returns: `columns[{name,type}]`, `rows`, `total_rows`, `returned_rows`,
  `truncated`, `duration_ms`, optional `executed_sql` (configurable).
- Arguments: `search_schema(query,limit?)`, `get_metric(names[])`,
  `resolve_values(text)`, `run_sql(sql,purpose?,max_rows?)`.
- Domain failures raise MCP `ToolError`: `is_error=true`,
  `structured_content=null`, and JSON error text in `content[0].text`
  (e.g. `Error executing tool run_sql: {"error":"BASE_TABLE_FORBIDDEN",...}`).
  Parse the JSON object after the prefix; common codes:
  `BASE_TABLE_FORBIDDEN`, `NOT_SELECT`, `SQL_BLOCKED`, `SQL_TIMEOUT`,
  `SQL_ERROR`, `INVALID_ARGS`, `RATE_LIMITED` (and `UNAUTHORIZED` only when
  `auth_mode=bearer`).
- Large results are capped by `max_rows` (service max 5000) and
  `RESULT_MAX_BYTES` (8MB); `truncated=true` means the caller must narrow the query.
  There is no pagination in v1.
- Tool calls are stateless and read-only; reuse one MCP session for multiple
  tool calls to reduce handshake overhead.

## Security & limits

- Only `DPS_His_confirm` / `DPS_WIP` / `DPS_Consumables` are queryable.
- `_base` tables, DDL/DML, multi-statements and write operations are rejected.
- Row-level permissions are intentionally off in this deployment: any client that
  can reach the endpoint can read all rows in the three desensitized views. Keep
  the default `127.0.0.1` binding; use reverse-proxy ACL/TLS/mTLS for cross-host.
- `auth_mode=none` skips token validation (caller_id is `anonymous`) and may bind
  any `HOST`; use firewall ACL/reverse proxy when exposing it beyond localhost.
  Optional `auth_mode=bearer` stores tokens as SHA-256 hashes and requires at least
  one valid token at startup; logs contain `caller_id` / `request_id` only, never
  raw tokens.
- Rate limit (`RATE_LIMIT_PER_MINUTE`, default 120) counts **MCP tool calls** in a
  sliding 60s window: per token in bearer mode, or per `mcp-session-id` (falling
  back to client address) in the default none mode. Session handshake,
  notifications, `tools/list` and `resources/read` do not consume quota. 401
  (bearer only) / 429 responses are logged with status and `request_id`.
- `MAX_CONCURRENT_QUERIES` and `MSSQL_CONCURRENCY` both cap concurrent SQL
  executions (effective limit = min of the two; default 3).

## Test

```bash
cd sapmcp
uv sync
uv run pytest -q                    # unit tests; integration tests excluded by default
uv run pytest tests/integration -m integration  # requires SAP connection config
uv run ruff check .
```
