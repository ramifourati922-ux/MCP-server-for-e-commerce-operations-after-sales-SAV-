"""Streamable HTTP: bearer auth and scopes, roles, CORS, DNS-rebinding checks, limits.

The real Starlette app runs in process behind httpx2's ASGI transport, with the SDK client on top.
"""

import hashlib
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette

from sav_mcp import actor
from sav_mcp.auth import create_token, load_tokens
from sav_mcp.config import get_settings
from sav_mcp.http_app import create_app
from tests.helpers import call, error_of, scalar

BASE = "http://127.0.0.1:8100"
WRITE_TOOLS = {
    "issue_refund",
    "create_return_request",
    "reserve_stock",
    "update_ticket_status",
    "add_ticket_note",
}


@pytest.fixture
async def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    tokens_file = tmp_path / "tokens.json"
    tokens = {
        role: create_token(tokens_file, f"{role}-bot", role)  # type: ignore[arg-type]
        for role in ("viewer", "agent", "admin")
    }
    settings = get_settings().model_copy(
        update={
            "tokens_file": tokens_file,
            "rate_limit_per_minute": 30,
            "max_body_bytes": 64 * 1024,
            "cors_origins": ["http://127.0.0.1:6274"],
        }
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        yield {"app": app, "tokens": tokens, "tokens_file": tokens_file}
    actor.require_token(False)


def http(app: Starlette, token: str | None = None, **headers: str) -> httpx2.AsyncClient:
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url=BASE, headers=headers
    )


@asynccontextmanager
async def mcp_client(app: Starlette, token: str) -> AsyncIterator[Client]:
    async with (
        http(app, token) as h,
        Client(streamable_http_client(f"{BASE}/mcp", http_client=h)) as c,
    ):
        yield c


async def test_tokens_are_stored_hashed(setup: dict[str, Any]) -> None:
    text = setup["tokens_file"].read_text(encoding="utf-8")
    for token in setup["tokens"].values():
        assert token.startswith("sav_") and len(token) > 40
        assert token not in text
        assert hashlib.sha256(token.encode()).hexdigest() in text
    assert {(e.subject, e.role) for e in load_tokens(setup["tokens_file"])} == {
        ("viewer-bot", "viewer"),
        ("agent-bot", "agent"),
        ("admin-bot", "admin"),
    }


async def test_missing_or_bad_token_gets_401_challenge(setup: dict[str, Any]) -> None:
    for token in (None, "sav_not-a-real-token"):
        async with http(setup["app"], token) as h:
            response = await h.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            )
        assert response.status_code == 401
        challenge = response.headers["www-authenticate"]
        assert challenge.startswith("Bearer")
        assert f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in challenge


async def test_protected_resource_metadata(setup: dict[str, Any]) -> None:
    async with http(setup["app"]) as h:
        response = await h.get("/.well-known/oauth-protected-resource/mcp")
    assert response.status_code == 200
    meta = response.json()
    assert meta["resource"] == f"{BASE}/mcp"
    assert meta["scopes_supported"] == ["read", "write", "admin"]


async def test_viewer_sees_only_read_tools(setup: dict[str, Any]) -> None:
    async with mcp_client(setup["app"], setup["tokens"]["viewer"]) as c:
        assert c.protocol_version == "2026-07-28"
        names = {t.name for t in (await c.list_tools()).tools}
        assert "get_order" in names and not names & WRITE_TOOLS
        order = await call(c, "get_order", {"order": "1"})
        assert order["id"] == 1
        denied = await error_of(
            c,
            "reserve_stock",
            {
                "product": "FIX-COFFEE-01",
                "warehouse": "SFX1",
                "quantity": 1,
                "reason": "x",
                "idempotency_key": f"k-{uuid.uuid4().hex}",
                "dry_run": True,
            },
        )
        assert denied["code"] == "permission_denied"


async def test_agent_writes_are_audited_under_its_subject(setup: dict[str, Any]) -> None:
    key = f"k-{uuid.uuid4().hex}"
    async with mcp_client(setup["app"], setup["tokens"]["agent"]) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert names >= WRITE_TOOLS
        out = await call(
            c,
            "reserve_stock",
            {
                "product": "FIX-COFFEE-01",
                "warehouse": "SFX1",
                "quantity": 1,
                "reason": "test",
                "idempotency_key": key,
                "dry_run": True,
            },
        )
        assert out["status"] == "previewed"
        unmask = await error_of(c, "get_customer", {"customer": "1", "unmask": True})
        assert unmask["code"] == "permission_denied"
    assert (
        scalar("SELECT actor || '/' || role FROM audit_log WHERE idempotency_key = %s", key)
        == "agent-bot/agent"
    )


async def test_admin_can_unmask(setup: dict[str, Any]) -> None:
    async with mcp_client(setup["app"], setup["tokens"]["admin"]) as c:
        out = await call(c, "get_customer", {"customer": "1", "unmask": True})
    assert out["pii_masked"] is False
    assert "***" not in out["email"]


async def test_rate_limit_per_token(setup: dict[str, Any]) -> None:
    statuses = []
    async with http(setup["app"], setup["tokens"]["viewer"]) as h:
        for _ in range(32):
            response = await h.post("/mcp", json={})
            statuses.append(response.status_code)
    assert statuses[:30].count(429) == 0
    assert statuses[30:] == [429, 429]
    assert int(response.headers["retry-after"]) >= 1
    assert response.json()["error"]["code"] == "rate_limited"
    async with http(setup["app"], setup["tokens"]["agent"]) as h:  # another token is unaffected
        assert (await h.post("/mcp", json={})).status_code != 429


async def test_request_size_limit(setup: dict[str, Any]) -> None:
    async with http(setup["app"], setup["tokens"]["agent"]) as h:
        response = await h.post(
            "/mcp", content=b"x" * (65 * 1024), headers={"content-type": "application/json"}
        )
    assert response.status_code == 413


async def test_cors_only_for_allowed_origins(setup: dict[str, Any]) -> None:
    preflight = {
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    }
    async with http(setup["app"]) as h:
        ok = await h.options("/mcp", headers={"Origin": "http://127.0.0.1:6274", **preflight})
        bad = await h.options("/mcp", headers={"Origin": "https://evil.example", **preflight})
    assert ok.headers["access-control-allow-origin"] == "http://127.0.0.1:6274"
    assert "access-control-allow-origin" not in bad.headers


async def test_dns_rebinding_protection(setup: dict[str, Any]) -> None:
    token = setup["tokens"]["viewer"]
    async with http(setup["app"], token, Origin="https://evil.example") as h:
        evil_origin = await h.post("/mcp", json={})
    async with http(setup["app"], token, Host="attacker.example") as h:
        evil_host = await h.post("/mcp", json={})
    assert evil_origin.status_code == 403
    assert evil_host.status_code in (403, 421)


async def test_health_needs_no_token(setup: dict[str, Any]) -> None:
    async with http(setup["app"]) as h:
        response = await h.get("/health")
    assert response.json() == {"status": "ok", "database": "ok"}
