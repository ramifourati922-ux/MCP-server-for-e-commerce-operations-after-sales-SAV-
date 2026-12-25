"""The RAG and Text-to-SQL clients, against fake HTTP services."""

import json

import httpx
import pytest
from pydantic import SecretStr

from sav_mcp.config import get_settings
from sav_mcp.errors import Unavailable
from sav_mcp.services import integrations


@pytest.fixture
def enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    s = get_settings()
    monkeypatch.setattr(s, "rag_enabled", True)
    monkeypatch.setattr(s, "warehouse_enabled", True)
    monkeypatch.setattr(s, "rag_api_key", SecretStr("test-key"))


def sse(*events: tuple[str, dict[str, object]]) -> str:
    return "".join(f"event: {e}\ndata: {json.dumps(d)}\n\n" for e, d in events)


@pytest.mark.usefixtures("enabled")
async def test_search_docs_reads_final_event() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["key"] = request.headers["X-API-Key"]
        seen["body"] = request.content.decode()
        body = sse(
            ("conversation", {"conversation_id": "c1"}),
            ("token", {"text": "La garantie"}),
            (
                "final",
                {
                    "answer": "La garantie est de 2 ans.",
                    "citations": [
                        {"source": "garantie.pdf", "title": "Garantie", "url": None},
                        {"source": "garantie.pdf", "title": "Garantie", "url": None},
                    ],
                },
            ),
        )
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        out = await integrations.search_docs("Quelle garantie ?", client)
    assert out.answer == "La garantie est de 2 ans."
    assert [s.source for s in out.sources] == ["garantie.pdf"]
    assert seen["key"] == "test-key"
    assert json.loads(seen["body"]) == {"message": "Quelle garantie ?"}


@pytest.mark.usefixtures("enabled")
async def test_search_docs_reports_service_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=sse(("error", {"message": "quota"})))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(Unavailable, match="quota"):
            await integrations.search_docs("x?", client)

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async with httpx.AsyncClient(transport=httpx.MockTransport(down)) as client:
        with pytest.raises(Unavailable, match="ConnectError"):
            await integrations.search_docs("x?", client)


@pytest.mark.usefixtures("enabled")
async def test_ask_warehouse() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/ask"
        rows = [{"month": f"2026-{m:02d}", "revenue": m} for m in range(1, 13)] * 10
        return httpx.Response(200, json={"answer": "ok", "sql": "SELECT 1", "rows": rows})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        out = await integrations.ask_warehouse("CA par mois ?", client)
    assert out.sql == "SELECT 1"
    assert len(out.rows) == integrations.MAX_ROWS
