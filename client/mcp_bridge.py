"""Connects the agent to the SAV MCP server with the official SDK client (stdio or HTTP).

langchain-mcp-adapters is not used: its current release requires mcp<2, and this server targets
the 2026-07-28 protocol through mcp 2.x. The bridge is small: list tools, call them, read
resources, answer elicitation requests.
"""

import json
import os
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import httpx2
from mcp import Client, StdioServerParameters
from mcp.client.streamable_http import streamable_http_client
from mcp_types import ElicitRequestParams, ElicitResult

MAX_RESULT_CHARS = 6000
READ_RESOURCE = "read_resource"

# Decides on an elicitation (e.g. "approve this refund?"). Returns accept/decline/cancel + data.
Approver = Callable[[str, dict[str, Any]], Awaitable[tuple[str, dict[str, Any] | None]]]


@dataclass
class ToolOutcome:
    name: str
    arguments: dict[str, Any]
    text: str
    is_error: bool
    error_code: str | None
    latency_s: float


def compact_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Smaller JSON schemas for small models: `anyOf [X, null]` becomes X, titles go."""
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "title":
            continue
        if key == "anyOf" and isinstance(value, list):
            options = [v for v in value if v != {"type": "null"}]
            if len(options) == 1:
                out.update(compact_schema(options[0]))
                continue
        if isinstance(value, dict):
            out[key] = (
                {k: compact_schema(v) for k, v in value.items()}
                if key == "properties"
                else compact_schema(value)
            )
        elif isinstance(value, list):
            out[key] = [compact_schema(v) for v in value]
        else:
            out[key] = value
    return out


def _clip(text: str) -> str:
    if len(text) <= MAX_RESULT_CHARS:
        return text
    return text[:MAX_RESULT_CHARS] + f"... [truncated {len(text) - MAX_RESULT_CHARS} chars]"


class MCPBridge:
    def __init__(self, client: Client) -> None:
        self.client = client
        self.resources: list[str] = []

    async def openai_tools(self) -> list[dict[str, Any]]:
        tools = (await self.client.list_tools()).tools
        self.resources = [str(r.uri) for r in (await self.client.list_resources()).resources]
        templates = [
            t.uri_template for t in (await self.client.list_resource_templates()).resource_templates
        ]
        specs = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": (t.description or "").strip(),
                    "parameters": compact_schema(t.input_schema),
                },
            }
            for t in tools
        ]
        specs.append(
            {
                "type": "function",
                "function": {
                    "name": READ_RESOURCE,
                    "description": "Read a server document: "
                    + ", ".join(self.resources + templates)
                    + ". Read the policy before answering a policy question.",
                    "parameters": {
                        "type": "object",
                        "properties": {"uri": {"type": "string"}},
                        "required": ["uri"],
                    },
                },
            }
        )
        return specs

    async def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        start = time.monotonic()
        error_code = None
        try:
            if name == READ_RESOURCE:
                result = await self.client.read_resource(str(arguments.get("uri", "")))
                text = "\n".join(getattr(c, "text", "") for c in result.contents)
                is_error = False
            else:
                call = await self.client.call_tool(name, arguments)
                text = "\n".join(getattr(c, "text", "") for c in call.content)
                is_error = bool(call.is_error)
                if is_error:
                    try:
                        error_code = json.loads(text)["error"]["code"]
                    except (ValueError, KeyError, TypeError):
                        error_code = "unknown"
        except Exception as exc:  # protocol errors: unknown tool, bad resource URI
            text = json.dumps({"error": {"code": "protocol_error", "message": str(exc)}})
            is_error, error_code = True, "protocol_error"
        return ToolOutcome(
            name, arguments, _clip(text), is_error, error_code, time.monotonic() - start
        )

    async def prompt(self, name: str, arguments: dict[str, str]) -> str:
        result = await self.client.get_prompt(name, arguments)
        return "\n\n".join(getattr(m.content, "text", "") for m in result.messages)


def _elicitation_callback(approver: Approver) -> Any:
    async def callback(context: Any, params: ElicitRequestParams) -> ElicitResult:
        schema = getattr(params, "requested_schema", None) or {}
        action, content = await approver(params.message, schema)
        return ElicitResult(action=action, content=content)  # type: ignore[arg-type]

    return callback


@asynccontextmanager
async def connect(
    http_url: str | None = None,
    token_file: Path | None = None,
    approver: Approver | None = None,
) -> AsyncIterator[MCPBridge]:
    """stdio (default): launches `python -m sav_mcp serve` with this environment."""
    callback = _elicitation_callback(approver) if approver else None
    if http_url:
        token = os.environ.get("SAV_TOKEN", "")
        if token_file:
            token = (await anyio.Path(token_file).read_text(encoding="utf-8")).strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with (
            httpx2.AsyncClient(headers=headers, timeout=60) as http,
            Client(
                streamable_http_client(http_url, http_client=http), elicitation_callback=callback
            ) as client,
        ):
            yield MCPBridge(client)
        return
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "sav_mcp", "serve", "--transport", "stdio"],
        env=dict(os.environ),
    )
    async with Client(params, elicitation_callback=callback) as client:
        yield MCPBridge(client)
