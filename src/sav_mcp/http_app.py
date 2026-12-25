"""Streamable HTTP transport with authentication, CORS, rate limits and size limits.

Layers, outermost first:
1. CORS: only the configured origins (e.g. MCP Inspector) get CORS headers.
2. Rate limit: per bearer token (hashed), or per client address without one. 429 + Retry-After.
3. The SDK app: Host/Origin validation against DNS rebinding, request body limit, bearer
   authentication (401/403 with WWW-Authenticate, RFC 9728 metadata), then the MCP endpoint.
"""

import hashlib
import logging
import math
import time
from collections import defaultdict, deque

import uvicorn
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import text
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from sav_mcp import actor
from sav_mcp.auth import StaticTokenVerifier
from sav_mcp.config import Settings, get_settings
from sav_mcp.db.session import session_scope
from sav_mcp.server import build_server

logger = logging.getLogger(__name__)
SCOPES = ["read", "write", "admin"]
MCP_HEADERS = [
    "authorization",
    "content-type",
    "accept",
    "mcp-protocol-version",
    "mcp-method",
    "mcp-name",
    "mcp-session-id",
    "last-event-id",
]


class RateLimitMiddleware:
    """Sliding one-minute window per caller. In memory: one process, which is how this runs."""

    def __init__(self, app: ASGIApp, per_minute: int, window_s: float = 60.0) -> None:
        self.app = app
        self.per_minute = per_minute
        self.window_s = window_s
        self.hits: dict[str, deque[float]] = defaultdict(deque)

    @staticmethod
    def caller(scope: Scope) -> str:
        for name, value in scope.get("headers", []):
            if name == b"authorization":
                return "token:" + hashlib.sha256(value).hexdigest()[:16]
        client = scope.get("client")
        return f"ip:{client[0] if client else 'unknown'}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] == "/health" or scope["method"] == "OPTIONS":
            await self.app(scope, receive, send)
            return
        now = time.monotonic()
        hits = self.hits[self.caller(scope)]
        while hits and hits[0] <= now - self.window_s:
            hits.popleft()
        if len(hits) >= self.per_minute:
            retry = max(1, math.ceil(hits[0] + self.window_s - now))
            body = {
                "error": {
                    "code": "rate_limited",
                    "retryable": True,
                    "message": f"More than {self.per_minute} requests per minute.",
                    "hint": f"Wait {retry} s before retrying.",
                }
            }
            response = JSONResponse(body, status_code=429, headers={"Retry-After": str(retry)})
            await response(scope, receive, send)
            return
        hits.append(now)
        await self.app(scope, receive, send)


class ContentLengthLimit:
    """Refuse declared oversized bodies before reading them (the SDK also caps what it reads)."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            for name, value in scope.get("headers", []):
                if name == b"content-length" and value.isdigit() and int(value) > self.max_bytes:
                    response = JSONResponse(
                        {
                            "error": {
                                "code": "payload_too_large",
                                "retryable": False,
                                "message": f"Request bodies are limited to {self.max_bytes} bytes.",
                            }
                        },
                        status_code=413,
                    )
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def create_app(settings: Settings | None = None) -> Starlette:
    s = settings or get_settings()
    actor.require_token()
    resource = f"{s.public_url.rstrip('/')}/mcp"
    verifier = StaticTokenVerifier(s.tokens_file, resource)
    mcp = build_server(
        token_verifier=verifier,
        auth=AuthSettings(
            # No separate authorization server: tokens are issued out of band (see auth.py).
            issuer_url=s.public_url,
            resource_server_url=resource,
            required_scopes=["read"],
            scopes_supported=SCOPES,
            validate_token_resource=True,  # audience check (RFC 8707)
        ),
    )

    @mcp.custom_route("/health", methods=["GET"])  # type: ignore[untyped-decorator]
    async def health(_: Request) -> Response:
        try:
            async with session_scope() as session:
                await session.execute(text("SELECT 1"))
        except Exception:
            logger.exception("Health check: database unreachable")
            return JSONResponse({"status": "degraded", "database": "unreachable"}, 503)
        return JSONResponse({"status": "ok", "database": "ok"})

    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=s.max_body_bytes,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=s.allowed_hosts,
            allowed_origins=s.cors_origins,
        ),
        host=s.http_host,
    )
    app.add_middleware(ContentLengthLimit, max_bytes=s.max_body_bytes)
    app.add_middleware(RateLimitMiddleware, per_minute=s.rate_limit_per_minute)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=s.cors_origins,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=MCP_HEADERS,
        expose_headers=["mcp-session-id", "www-authenticate", "retry-after"],
        max_age=600,
    )
    return app


def serve_http(host: str | None = None, port: int | None = None) -> None:
    s = get_settings()
    host = host or s.http_host
    if host not in ("127.0.0.1", "::1"):
        logger.warning("Listening on %s: make sure a firewall or reverse proxy fronts it.", host)
    if not s.tokens_file.exists():
        logger.warning(
            "No token file at %s: every request will get 401. Create one with "
            "`sav-mcp tokens create --subject NAME --role viewer|agent|admin`.",
            s.tokens_file,
        )
    uvicorn.run(
        create_app(s), host=host, port=port or s.http_port, log_config=None, server_header=False
    )
