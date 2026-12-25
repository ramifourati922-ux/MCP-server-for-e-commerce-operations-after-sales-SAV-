"""Resources: the database schema, the three policies, and one order per URI."""

from collections.abc import Callable
from importlib.resources import files
from string import Template

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ResourceNotFoundError
from sqlalchemy import Table

from sav_mcp.config import get_settings
from sav_mcp.db.models import Base
from sav_mcp.db.session import session_scope
from sav_mcp.errors import NotFound, SavError
from sav_mcp.services import orders

HIDDEN_TABLES = {"idempotency_keys", "app_meta"}
POLICIES = {
    "returns": "Return policy: 14-day window, eligible orders, reason codes, hygiene products",
    "refunds": "Refund policy: per-role limits, which orders, methods, human confirmation",
    "shipping": "Shipping policy: warehouses, delivery times, fees, what to do when late",
}


def schema_markdown() -> str:
    lines = [
        "# Operational database (PostgreSQL)",
        "",
        "Money columns are NUMERIC(12,3) in TND. Times are UTC. Statuses are lowercase strings.",
        "",
    ]
    for table in Base.metadata.sorted_tables:
        if table.name in HIDDEN_TABLES:
            continue
        lines += _table_markdown(table)
    return "\n".join(lines)


def _table_markdown(table: Table) -> list[str]:
    out = [f"## {table.name}", "", table.comment or "", "", "| column | type | description |"]
    out.append("|---|---|---|")
    for col in table.columns:
        notes = []
        if col.primary_key:
            notes.append("primary key")
        for fk in col.foreign_keys:
            notes.append(f"→ {fk.target_fullname}")
        if col.comment:
            notes.append(col.comment)
        out.append(f"| {col.name} | {col.type} | {'; '.join(notes)} |")
    return [*out, ""]


def policy_markdown(name: str) -> str:
    s = get_settings()
    text = (files("sav_mcp") / "policies" / f"{name}.md").read_text(encoding="utf-8")
    return Template(text).safe_substitute(
        return_window_days=s.return_window_days,
        refund_limit_agent=f"{s.refund_limit_agent:.0f}",
        refund_limit_admin=f"{s.refund_limit_admin:.0f}",
    )


def register(mcp: MCPServer) -> None:
    @mcp.resource(
        "schema://database",
        name="database-schema",
        title="Database schema",
        description="Tables and columns of the operational database, with descriptions",
        mime_type="text/markdown",
    )
    def database_schema() -> str:
        return schema_markdown()

    def reader(name: str) -> Callable[[], str]:
        def read_policy() -> str:
            return policy_markdown(name)

        read_policy.__name__ = f"policy_{name}"
        return read_policy

    for name, description in POLICIES.items():
        mcp.resource(
            f"policy://{name}",
            name=f"policy-{name}",
            title=f"{name.capitalize()} policy",
            description=description,
            mime_type="text/markdown",
        )(reader(name))

    @mcp.resource(
        "order://{order_id}",
        name="order",
        title="Order",
        description="One order as JSON (same content as the get_order tool). "
        "order_id is the order number (ORD-0012345) or its numeric id.",
        mime_type="application/json",
    )
    async def order_resource(order_id: str) -> str:
        try:
            async with session_scope() as s:
                detail = await orders.get_order(s, order_id)
        except NotFound as exc:
            raise ResourceNotFoundError(exc.message) from None
        except SavError as exc:
            raise ResourceError(exc.message) from None
        return detail.model_dump_json(indent=2)
