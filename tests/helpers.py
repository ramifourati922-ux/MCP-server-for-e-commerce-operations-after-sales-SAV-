"""Calling the server through a real MCP client (in memory) and reading results."""

import json
from typing import Any

import psycopg
from mcp import Client

from tests.conftest import TEST_URL


class ToolFailed(AssertionError):
    def __init__(self, error: dict[str, Any]) -> None:
        super().__init__(json.dumps(error, ensure_ascii=False))
        self.error = error


async def call(client: Client, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Structured result of a successful call; raises ToolFailed with the error payload."""
    result = await client.call_tool(name, args or {})
    text = result.content[0].text if result.content else ""  # type: ignore[union-attr]
    if result.is_error:
        raise ToolFailed(json.loads(text)["error"])
    assert result.structured_content is not None, f"{name} returned no structured content"
    return result.structured_content


async def error_of(client: Client, name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        await call(client, name, args)
    except ToolFailed as exc:
        return exc.error
    raise AssertionError(f"{name} succeeded but an error was expected")


def sql(query: str, *params: Any) -> list[tuple[Any, ...]]:
    with psycopg.connect(TEST_URL.replace("postgresql+psycopg://", "postgresql://")) as conn:
        return conn.execute(query, params).fetchall()  # type: ignore[arg-type]


def scalar(query: str, *params: Any) -> Any:
    rows = sql(query, *params)
    return rows[0][0] if rows else None


def customer_id(email: str) -> int:
    return int(scalar("SELECT id FROM customers WHERE email = %s", email))
