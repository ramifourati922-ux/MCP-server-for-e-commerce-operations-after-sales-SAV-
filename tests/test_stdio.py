"""The real stdio transport: a subprocess, as Claude Desktop and Claude Code launch it.

If anything but protocol messages reached stdout (a print, a log line), the client would fail
to parse it and this test would break.
"""

import os
import sys

from mcp import Client, StdioServerParameters

from tests.conftest import TEST_URL
from tests.helpers import call


async def test_stdio_subprocess_end_to_end() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "sav_mcp", "serve", "--transport", "stdio"],
        env={
            **os.environ,
            "SAV_DATABASE_URL": TEST_URL,
            "SAV_LOG_LEVEL": "DEBUG",
            "SAV_STDIO_ROLE": "viewer",
        },
    )
    async with Client(params) as client:
        tools = {t.name for t in (await client.list_tools()).tools}
        assert "get_order" in tools and "issue_refund" not in tools
        order = await call(client, "get_order", {"order": "ORD-0000001"})
        assert order["order_number"] == "ORD-0000001"
        policy = await client.read_resource("policy://returns")
        assert "14 days" in policy.contents[0].text  # type: ignore[union-attr]
