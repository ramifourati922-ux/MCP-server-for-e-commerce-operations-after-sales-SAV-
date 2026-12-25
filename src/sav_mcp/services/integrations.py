"""Calls to the sibling projects. Each one is behind a feature flag and fails soft.

- Agentic RAG: POST /chat streams server-sent events; the `final` event carries the answer and
  citations. Requires an X-API-Key.
- Text-to-SQL: POST /ask {"question"} returns JSON with an answer, the SQL and rows.
"""

import json
import logging
from typing import Any

import httpx

from sav_mcp.config import get_settings
from sav_mcp.errors import Unavailable
from sav_mcp.schemas import DocHit, DocsAnswer, WarehouseAnswer

logger = logging.getLogger(__name__)
MAX_ROWS = 50


def _unavailable(service: str, flag: str, reason: str) -> Unavailable:
    return Unavailable(
        f"The {service} is not available: {reason}.",
        hint=f"Answer from the other tools and resources, or ask an operator to start it "
        f"(SAV_{flag}=true).",
    )


async def search_docs(question: str, client: httpx.AsyncClient | None = None) -> DocsAnswer:
    s = get_settings()
    if not s.rag_enabled:
        raise _unavailable("documentation search", "RAG_ENABLED", "it is switched off")
    headers = {"Accept": "text/event-stream"}
    if s.rag_api_key:
        headers["X-API-Key"] = s.rag_api_key.get_secret_value()
    owns = client is None
    client = client or httpx.AsyncClient(timeout=s.integration_timeout_s)
    final: dict[str, Any] | None = None
    error: str | None = None
    try:
        async with client.stream(
            "POST", f"{s.rag_url.rstrip('/')}/chat", json={"message": question}, headers=headers
        ) as response:
            if response.status_code != 200:
                raise _unavailable(
                    "documentation search", "RAG_ENABLED", f"HTTP {response.status_code}"
                )
            event = ""
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:") and event in ("final", "error"):
                    data = json.loads(line[5:])
                    if event == "final":
                        final = data
                    else:
                        error = str(data.get("message", "unknown error"))
    except httpx.HTTPError as exc:
        raise _unavailable("documentation search", "RAG_ENABLED", type(exc).__name__) from exc
    finally:
        if owns:
            await client.aclose()
    if final is None:
        raise _unavailable("documentation search", "RAG_ENABLED", error or "no answer")
    seen: dict[str, DocHit] = {}
    for c in final.get("citations", []):
        seen.setdefault(
            c.get("source", ""),
            DocHit(title=c.get("title", ""), source=c.get("source", ""), url=c.get("url")),
        )
    return DocsAnswer(
        answer=final.get("answer", ""), sources=list(seen.values()), backend="agentic-rag"
    )


async def ask_warehouse(question: str, client: httpx.AsyncClient | None = None) -> WarehouseAnswer:
    s = get_settings()
    if not s.warehouse_enabled:
        raise _unavailable("BI warehouse", "WAREHOUSE_ENABLED", "it is switched off")
    owns = client is None
    client = client or httpx.AsyncClient(timeout=s.integration_timeout_s)
    try:
        response = await client.post(
            f"{s.warehouse_url.rstrip('/')}/ask", json={"question": question}
        )
        if response.status_code != 200:
            raise _unavailable("BI warehouse", "WAREHOUSE_ENABLED", f"HTTP {response.status_code}")
        data = response.json()
    except httpx.HTTPError as exc:
        raise _unavailable("BI warehouse", "WAREHOUSE_ENABLED", type(exc).__name__) from exc
    finally:
        if owns:
            await client.aclose()
    rows = data.get("rows") or data.get("data") or []
    return WarehouseAnswer(
        answer=str(data.get("answer", "")),
        sql=data.get("sql"),
        rows=[r for r in rows[:MAX_ROWS] if isinstance(r, dict)],
        backend="text-to-sql",
    )
