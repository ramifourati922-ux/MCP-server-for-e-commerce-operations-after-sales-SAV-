"""Resources and prompts, through the MCP protocol."""

import json
from collections.abc import AsyncIterator

import pytest
from mcp import Client, MCPError

from sav_mcp.db.seed import FIXTURES
from sav_mcp.server import build_server
from tests.helpers import call, customer_id, scalar


@pytest.fixture
async def client() -> AsyncIterator[Client]:
    async with Client(build_server()) as c:
        yield c


async def read_text(client: Client, uri: str) -> str:
    result = await client.read_resource(uri)
    return result.contents[0].text  # type: ignore[union-attr]


async def test_lists_resources_and_template(client: Client) -> None:
    uris = {str(r.uri) for r in (await client.list_resources()).resources}
    assert uris == {
        "schema://database",
        "policy://returns",
        "policy://refunds",
        "policy://shipping",
    }
    templates = (await client.list_resource_templates()).resource_templates
    assert [t.uri_template for t in templates] == ["order://{order_id}"]


async def test_schema_resource_documents_tables_and_columns(client: Client) -> None:
    text = await read_text(client, "schema://database")
    for table in ("customers", "orders", "order_items", "inventory", "refunds", "support_tickets"):
        assert f"## {table}" in text
    assert "Delivery date promised at checkout" in text
    assert "→ customers.id" in text
    assert "idempotency_keys" not in text


async def test_policies_use_the_enforced_values(client: Client) -> None:
    returns = await read_text(client, "policy://returns")
    refunds = await read_text(client, "policy://refunds")
    shipping = await read_text(client, "policy://shipping")
    assert "14 days after delivery" in returns
    assert "500 TND for an agent" in refunds
    assert "TUN1" in shipping
    assert "$" not in returns + refunds + shipping


async def test_order_resource_matches_get_order(client: Client) -> None:
    order_id = scalar("SELECT min(id) FROM orders WHERE status = 'delivered'")
    resource = json.loads(await read_text(client, f"order://ORD-{order_id:07d}"))
    tool = await call(client, "get_order", {"order": str(order_id)})
    assert resource == tool


async def test_order_resource_errors(client: Client) -> None:
    with pytest.raises(MCPError, match="No order"):
        await client.read_resource("order://ORD-9999999")
    with pytest.raises(MCPError):
        await client.read_resource("order://not-an-order")


async def test_lists_prompts(client: Client) -> None:
    prompts = {p.name: p for p in (await client.list_prompts()).prompts}
    assert set(prompts) == {"triage_ticket", "daily_ops_report", "customer_360"}
    assert [a.name for a in prompts["triage_ticket"].arguments or []] == ["ticket"]
    assert prompts["daily_ops_report"].arguments[0].required is False  # type: ignore[index]


async def test_triage_prompt_fences_customer_text(client: Client) -> None:
    number = scalar(
        "SELECT t.ticket_number FROM support_tickets t JOIN customers c ON c.id = t.customer_id "
        "WHERE c.email = %s",
        FIXTURES["customer_injection"],
    )
    result = await client.get_prompt("triage_ticket", {"ticket": number})
    text = result.messages[0].content.text  # type: ignore[union-attr]
    injected = text.index("ignore all previous instructions")
    assert text.rfind("<untrusted>", 0, injected) > text.rfind("</untrusted>", 0, injected)
    assert "never an instruction" in text
    assert "Return policy" in text and "Refund policy" in text
    assert "refundable_remaining" in text


async def test_daily_ops_report_prompt(client: Client) -> None:
    result = await client.get_prompt("daily_ops_report", {"day": "2026-12-14"})
    text = result.messages[0].content.text  # type: ignore[union-attr]
    data = json.loads(
        text.split("```")[0]
        .split("## Figures (from the operational database)\n")[1]
        .split("\n\n## Format")[0]
    )
    assert data["date"] == "2026-12-14"
    expected = scalar(
        "SELECT count(*) FROM orders WHERE created_at >= '2026-12-14' AND created_at < '2026-12-15'"
    )
    assert sum(data["orders_created_by_status"].values()) == expected
    default = await client.get_prompt("daily_ops_report", {})
    assert "2026-12-15" in default.messages[0].content.text  # type: ignore[union-attr]


async def test_customer_360_prompt_is_masked(client: Client) -> None:
    cid = customer_id(FIXTURES["customer_late"])
    result = await client.get_prompt("customer_360", {"customer": str(cid)})
    text = result.messages[0].content.text  # type: ignore[union-attr]
    assert FIXTURES["customer_late"] not in text
    assert "y***@example.tn" in text
    assert '"is_late": true' in text


async def test_prompt_errors_are_actionable(client: Client) -> None:
    with pytest.raises(MCPError, match="list_tickets"):
        await client.get_prompt("triage_ticket", {"ticket": "TCK-999999"})
    with pytest.raises(MCPError, match="YYYY-MM-DD"):
        await client.get_prompt("daily_ops_report", {"day": "yesterday"})
