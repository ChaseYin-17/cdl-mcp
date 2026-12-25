"""MCP server assembly: tools, semantic catalog resource, health, auth, rate limit."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app import tools
from app.capabilities.sap.query import probe_connection
from app.core.config import AppSettings
from app.core.logging import get_logger
from app.semantic.registry import SemanticRegistry, format_metric_formula

logger = get_logger(__name__)

# Platform/probe alias in addition to the configurable health_path.
HEALTH_ALIASES = ("/-/healthy",)

_READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
)
_READ_ONLY_OPTIONAL_IDEMPOTENT = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=False,
)


def _catalog_payload(settings: AppSettings, registry: SemanticRegistry) -> dict:
    today = datetime.now(ZoneInfo(settings.business_tz)).strftime("%Y-%m-%d")
    metrics = []
    for m in registry.metrics.values():
        metrics.append(
            {
                "name": m.name,
                "display_name": m.display_name,
                "description": m.description,
                "formula": format_metric_formula(m.formula, today=today),
                "dimensions": list(getattr(m, "dimensions", []) or []),
                "caveats": list(getattr(m, "caveats", []) or []),
                "unit": getattr(m, "unit", ""),
                "pending_business_confirmation": bool(
                    getattr(m, "pending_business_confirmation", False)
                ),
            }
        )
    return {
        "version": registry.version,
        "business_tz": settings.business_tz,
        "today": today,
        "views": registry.all_view_summaries(),
        "metrics": metrics,
        "prompt": registry.build_system_prompt(today=today, business_tz=settings.business_tz),
    }


def _raise_if_error(outcome: tools.ToolOutcome) -> dict:
    if outcome.is_error:
        payload = outcome.payload
        # ToolError becomes CallToolResult(isError=true, content=[text]); structured
        # error details are kept as JSON text so callers can still parse them.
        raise ToolError(json.dumps(payload, ensure_ascii=False))
    return outcome.payload

_LARGE_RESULT_TEXT_LIMIT = 64 * 1024


def _sql_tool_result(payload: dict[str, Any]) -> CallToolResult:
    """Keep large run_sql results out of the duplicated text content."""
    full_text = json.dumps(payload, ensure_ascii=False, default=str)
    if len(full_text.encode("utf-8")) <= _LARGE_RESULT_TEXT_LIMIT:
        content = [TextContent(type="text", text=full_text)]
    else:
        summary = {
            "columns": [c.get("name") for c in payload.get("columns", [])],
            "returned_rows": payload.get("returned_rows"),
            "total_rows": payload.get("total_rows"),
            "truncated": payload.get("truncated"),
            "duration_ms": payload.get("duration_ms"),
            "note": "结果较大，完整 rows 见 structuredContent",
        }
        content = [TextContent(type="text", text=json.dumps(summary, ensure_ascii=False))]
    return CallToolResult(content=content, structured_content=payload)


class _HealthCache:
    def __init__(self, ttl_s: float):
        self._ttl_s = ttl_s
        self._value: tuple[bool, int, float] | None = None
        self._lock = asyncio.Lock()

    async def get(self, probe) -> tuple[bool, int]:
        now = time.monotonic()
        if self._value is not None and self._ttl_s > 0:
            ok, latency, stamp = self._value
            if now - stamp < self._ttl_s:
                return ok, latency
        async with self._lock:
            now = time.monotonic()
            if self._value is not None and self._ttl_s > 0:
                ok, latency, stamp = self._value
                if now - stamp < self._ttl_s:
                    return ok, latency
            ok, latency = await probe()
            self._value = (ok, latency, time.monotonic())
            return ok, latency


class _HealthRateLimiter:
    def __init__(self, limit_per_minute: int):
        self._limit = limit_per_minute
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        if self._limit <= 0:
            return True
        now = time.monotonic()
        if len(self._hits) > 1024:
            stale = [k for k, v in self._hits.items() if not v or now - v[-1] > 60]
            for k in stale:
                self._hits.pop(k, None)
        window = self._hits[key]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= self._limit:
            return False
        window.append(now)
        return True


def build_mcp_server(settings: AppSettings, registry: SemanticRegistry) -> MCPServer:
    server = MCPServer(
        name=settings.service_name,
        version=settings.service_version,
        instructions=(
            "SAP read-only data service: use search_schema/get_metric before writing SQL, "
            "resolve_values for entity codes, and run_sql for guarded T-SQL SELECT queries."
        ),
    )

    @server.tool(
        name="search_schema",
        description=(
            "根据问题关键词查找相关的数据视图与字段。写 SQL 前必须先调用本工具，确认可用视图名、"
            "字段名、枚举值与注意事项；query 留空列出全部视图概览。"
        ),
        annotations=_READ_ONLY,
        structured_output=True,
    )
    async def search_schema(
        query: Annotated[str, Field(description="问题关键词，或视图名如 DPS_WIP；留空列出全部视图概览")] = "",
        limit: Annotated[
            int | None,
            Field(description="最多返回几个视图，默认 3，范围 1-5", ge=1, le=5),
        ] = None,
    ) -> dict[str, Any]:
        return _raise_if_error(await tools.search_schema(settings, registry, query, limit))

    @server.tool(
        name="get_metric",
        description=(
            "获取业务指标的标准口径（定义、公式、默认时间范围、维度、注意事项）。"
            "涉及良率、报废率、达成率、产量、在制等指标时必须先调用。"
        ),
        annotations=_READ_ONLY,
        structured_output=True,
    )
    async def get_metric(
        names: Annotated[
            list[str], Field(description="指标名称或别名，如 ['良率']、['yield_rate']")
        ],
    ) -> dict[str, Any]:
        return _raise_if_error(await tools.get_metric(settings, registry, names))

    @server.tool(
        name="resolve_values",
        description=(
            "识别问题中出现的编码/名称属于哪个字段。用户直接给出值而未说明字段名时，"
            "必须先调用本工具确认字段，再写 SQL。"
        ),
        annotations=_READ_ONLY,
        structured_output=True,
    )
    async def resolve_values(
        text: Annotated[str, Field(description="用户原话或其中包含编码/名称的片段")]
    ) -> dict[str, Any]:
        return _raise_if_error(await tools.resolve_values(settings, registry, text))

    @server.tool(
        name="run_sql",
        description=(
            "执行一条 T-SQL 只读查询。只允许 SELECT，只能查询白名单视图；"
            "系统会自动加行数上限、超时与结果大小限制。"
        ),
        annotations=_READ_ONLY_OPTIONAL_IDEMPOTENT,
        structured_output=True,
    )
    async def run_sql(
        sql: Annotated[str, Field(description="单条只读 T-SQL SELECT 查询")],
        purpose: Annotated[str, Field(description="查询目的/对应用户问题，用于日志与问题对齐校验")] = "",
        max_rows: Annotated[
            int | None,
            Field(description="最多返回行数，默认服务上限，不能超过配置上限", ge=1),
        ] = None,
    ) -> dict[str, Any]:
        outcome = await tools.run_sql(settings, sql=sql, purpose=purpose, max_rows=max_rows)
        if outcome.is_error:
            return _raise_if_error(outcome)
        # Return CallToolResult directly so large results don't duplicate full rows in text.
        return _sql_tool_result(outcome.payload)  # type: ignore[return-value]

    @server.resource(
        "sap://semantic/catalog",
        name="SAP semantic catalog",
        description="语义层目录（视图、指标、口径提示词与版本号）",
        mime_type="application/json",
    )
    async def semantic_catalog() -> str:
        return json.dumps(_catalog_payload(settings, registry), ensure_ascii=False)

    health_cache = _HealthCache(settings.health_cache_ttl_s)
    health_limiter = _HealthRateLimiter(settings.health_rate_limit_per_minute)

    async def health(request: Request) -> Response:
        client = request.client.host if request.client else "unknown"
        if not health_limiter.allow(client):
            return JSONResponse(
                {"status": "rate_limited", "message": "健康检查过于频繁"},
                status_code=429,
                headers={"Retry-After": "60"},
            )
        sap_ok, sap_latency_ms = await health_cache.get(lambda: probe_connection(settings))
        return JSONResponse(
            {
                "status": "ok" if sap_ok else "degraded",
                "sap": sap_ok,
                "sap_latency_ms": sap_latency_ms,
                "semantic_views": len(registry.views),
                "semantic_metrics": len(registry.metrics),
                "semantic_version": registry.version,
                "service_version": settings.service_version,
            },
            status_code=200 if sap_ok else 503,
        )

    for path in dict.fromkeys((settings.health_path, *HEALTH_ALIASES)):
        server.custom_route(path, methods=["GET"])(health)

    return server


class BearerAuthMiddleware:
    """Pure-ASGI auth + MCP tool-call rate limit + request logging.

    Only JSON-RPC requests whose method is ``tools/call`` consume quota;
    session handshakes, notifications, tools/list and resources/read do not.
    In bearer mode quota is per token; in none mode it is per MCP session
    (falling back to client address) while logs keep caller_id=anonymous.
    401/429 responses are logged just like normal requests.
    """

    def __init__(
        self,
        app,
        settings: AppSettings,
        *,
        max_request_body_size: int = 4_194_304,
    ):
        self.app = app
        self.settings = settings
        self.max_request_body_size = max_request_body_size
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def _prune_buckets(self, now: float) -> None:
        if len(self._hits) <= 1024:
            return
        stale = [key for key, window in self._hits.items() if not window or now - window[-1] > 60]
        for key in stale:
            self._hits.pop(key, None)

    def _rate_limited(self, bucket: str) -> bool:
        now = time.monotonic()
        self._prune_buckets(now)
        window = self._hits[bucket]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= self.settings.rate_limit_per_minute:
            return True
        window.append(now)
        return False

    @staticmethod
    def _header(scope, name: bytes) -> str:
        for key, value in scope.get("headers", []):
            if key.lower() == name:
                return value.decode("latin1").strip()
        return ""

    @staticmethod
    def _request_id(scope) -> str:
        rid = BearerAuthMiddleware._header(scope, b"x-request-id")
        return rid or uuid.uuid4().hex

    @staticmethod
    def _rate_bucket(scope, caller: str) -> str:
        if caller != "anonymous":
            return caller
        session_id = BearerAuthMiddleware._header(scope, b"mcp-session-id")
        if session_id:
            return f"session:{session_id}"
        client = scope.get("client")
        host = client[0] if client else ""
        return f"ip:{host}" if host else "anonymous"

    @staticmethod
    async def _read_body(receive, max_bytes: int) -> tuple[bytes | None, Any]:
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunk = message.get("body", b"") or b""
            total += len(chunk)
            if total > max_bytes:
                return None, receive
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        consumed = False

        async def replay_receive():
            nonlocal consumed
            if not consumed:
                consumed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return body, replay_receive

    @staticmethod
    def _is_tool_call(body: bytes) -> bool:
        if not body:
            return False
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        messages = data if isinstance(data, list) else [data]
        return any(
            isinstance(item, dict) and item.get("method") == "tools/call"
            for item in messages
        )

    @staticmethod
    async def _reject(send, status: int, body: bytes, request_id: str) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"x-request-id", request_id.encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    def _log(self, *, caller: str, request_id: str, path: str, method: str, status: int, started: float) -> None:
        logger.info(
            "http_request",
            caller_id=caller,
            request_id=request_id,
            method=method,
            path=path,
            status=status,
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = time.monotonic()
        path = scope.get("path", "")
        method = scope.get("method", "")
        request_id = self._request_id(scope)
        caller = "health"
        if path not in {self.settings.health_path, *HEALTH_ALIASES}:
            auth = ""
            for key, value in scope.get("headers", []):
                if key.lower() == b"authorization":
                    auth = value.decode("latin1").strip()
                    break
            token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            if self.settings.auth_mode == "none":
                caller = "anonymous"
            else:
                caller = self.settings.authenticate_token(token) or ""
            if not caller:
                body = json.dumps(
                    {"error": "UNAUTHORIZED", "message": "无效或缺失的服务 token"},
                    ensure_ascii=False,
                ).encode("utf-8")
                await self._reject(send, 401, body, request_id)
                self._log(
                    caller="unknown", request_id=request_id, path=path,
                    method=method, status=401, started=started,
                )
                return
            if method == "POST" and path == self.settings.mcp_path:
                content_length = self._header(scope, b"content-length")
                too_large = False
                if content_length:
                    with contextlib.suppress(ValueError):
                        too_large = int(content_length) > self.max_request_body_size
                raw_body: bytes | None = b""
                if not too_large:
                    raw_body, receive = await self._read_body(
                        receive, self.max_request_body_size
                    )
                    too_large = raw_body is None
                if too_large:
                    body = json.dumps(
                        {"error": "REQUEST_TOO_LARGE", "message": "请求体过大"},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    await self._reject(send, 413, body, request_id)
                    self._log(
                        caller=caller, request_id=request_id, path=path,
                        method=method, status=413, started=started,
                    )
                    return
                bucket = self._rate_bucket(scope, caller)
                if self._is_tool_call(raw_body) and self._rate_limited(bucket):
                    body = json.dumps(
                        {"error": "RATE_LIMITED", "message": "工具调用过于频繁，请稍后重试"},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    await self._reject(send, 429, body, request_id)
                    self._log(
                        caller=caller, request_id=request_id, path=path,
                        method=method, status=429, started=started,
                    )
                    return

        status_code = 500

        async def send_wrapper(message):
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                headers_list = list(message.get("headers", []))
                headers_list.append((b"x-request-id", request_id.encode()))
                message = {**message, "headers": headers_list}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            self._log(
                caller=caller, request_id=request_id, path=path,
                method=method, status=status_code, started=started,
            )
