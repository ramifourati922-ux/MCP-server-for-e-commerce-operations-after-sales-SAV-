"""Write tools: business rules, validation, dry runs, idempotency, audit, approval, locking."""

import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import anyio
import pytest
from mcp import Client
from mcp_types import ElicitRequestParams, ElicitResult

from sav_mcp.actor import Actor
from sav_mcp.db.seed import FIXTURES
from sav_mcp.server import build_server
from sav_mcp.services import actions
from sav_mcp.services.writes import execute
from tests.helpers import call, customer_id, error_of, scalar, sql

pytestmark = pytest.mark.usefixtures("fresh_db")
AGENT = Actor("test-agent", frozenset({"read", "write"}))


def key() -> str:
    return f"test-{uuid.uuid4().hex}"


@pytest.fixture
async def client() -> AsyncIterator[Client]:
    async with Client(build_server()) as c:
        yield c


def yasmine_orders() -> dict[str, int]:
    """recent: delivered 5 days ago; old: delivered 30 days ago; late: in transit."""
    cid = customer_id(FIXTURES["customer_late"])
    rows = sql(
        "SELECT id, status, delivered_at FROM orders WHERE customer_id = %s ORDER BY id", cid
    )
    delivered = [r for r in rows if r[1] == "delivered"]
    return {
        "late": next(r[0] for r in rows if r[1] == "shipped"),
        "recent": max(delivered, key=lambda r: r[2])[0],
        "old": min(delivered, key=lambda r: r[2])[0],
    }


def audit(tool: str, k: str) -> list[str]:
    return [
        r[0]
        for r in sql(
            "SELECT outcome FROM audit_log WHERE tool = %s AND idempotency_key = %s ORDER BY id",
            tool,
            k,
        )
    ]


def first_line(order_id: int, category: str | None = None) -> tuple[int, str, int]:
    rows = sql(
        "SELECT i.id, p.sku, i.quantity, p.category FROM order_items i "
        "JOIN products p ON p.id = i.product_id WHERE i.order_id = %s ORDER BY i.id",
        order_id,
    )
    return next(
        (r[0], r[1], r[2])
        for r in rows
        if category is None or (r[3] == category)
        if category is not None or r[3] != "Beauté & Santé"
    )


# ---- returns --------------------------------------------------------------------------------
async def test_return_dry_run_then_apply_then_replay(client: Client) -> None:
    order = yasmine_orders()["recent"]
    _, sku, _ = first_line(order)
    k = key()
    args = {
        "order": str(order),
        "item": sku,
        "quantity": 1,
        "reason": "damaged",
        "idempotency_key": k,
    }
    before = scalar("SELECT count(*) FROM returns")

    preview = await call(client, "create_return_request", {**args, "dry_run": True})
    assert preview["status"] == "previewed"
    assert "rma_number" not in preview["changes"]
    assert scalar("SELECT count(*) FROM returns") == before

    applied = await call(client, "create_return_request", args)
    assert applied["status"] == "applied"
    rma = applied["changes"]["rma_number"]
    assert scalar("SELECT status FROM returns WHERE rma_number = %s", rma) == "requested"

    replay = await call(client, "create_return_request", args)
    assert replay["status"] == "replayed"
    assert replay["changes"]["rma_number"] == rma
    assert scalar("SELECT count(*) FROM returns") == before + 1
    assert audit("create_return_request", k) == ["previewed", "applied", "replayed"]

    conflict = await error_of(client, "create_return_request", {**args, "quantity": 2})
    assert conflict["code"] == "conflict"


async def test_return_refused_after_14_days(client: Client) -> None:
    order = yasmine_orders()["old"]
    _, sku, _ = first_line(order)
    k = key()
    error = await error_of(
        client,
        "create_return_request",
        {
            "order": str(order),
            "item": sku,
            "quantity": 1,
            "reason": "defective",
            "idempotency_key": k,
        },
    )
    assert error["code"] == "business_rule_violation"
    assert error["details"]["days_since_delivery"] == 30
    assert "policy://returns" in error["hint"]
    assert audit("create_return_request", k) == ["refused"]


async def test_return_refused_for_undelivered_order(client: Client) -> None:
    order = yasmine_orders()["late"]
    _, sku, _ = first_line(order)
    error = await error_of(
        client,
        "create_return_request",
        {
            "order": str(order),
            "item": sku,
            "quantity": 1,
            "reason": "damaged",
            "idempotency_key": key(),
        },
    )
    assert error["code"] == "business_rule_violation"
    assert "track_shipment" in error["hint"]


async def test_return_quantity_and_item_checks(client: Client) -> None:
    order = yasmine_orders()["recent"]
    rows = sql(
        "SELECT i.id, p.sku, i.quantity FROM order_items i JOIN products p "
        "ON p.id = i.product_id WHERE i.order_id = %s AND i.quantity = 2",
        order,
    )
    item_id, _, qty = rows[0]
    too_many = await error_of(
        client,
        "create_return_request",
        {
            "order": str(order),
            "item": str(item_id),
            "quantity": qty + 1,
            "reason": "damaged",
            "idempotency_key": key(),
        },
    )
    assert too_many["code"] == "business_rule_violation"
    unknown = await error_of(
        client,
        "create_return_request",
        {
            "order": str(order),
            "item": "NOPE-1",
            "quantity": 1,
            "reason": "damaged",
            "idempotency_key": key(),
        },
    )
    assert unknown["code"] == "invalid_argument"
    assert len(unknown["details"]["lines"]) == 3


async def test_hygiene_products_only_for_defects(client: Client) -> None:
    order = yasmine_orders()["recent"]
    _, sku, _ = first_line(order, category="Beauté & Santé")
    base = {"order": str(order), "item": sku, "quantity": 1}
    error = await error_of(
        client,
        "create_return_request",
        {**base, "reason": "changed_mind", "idempotency_key": key()},
    )
    assert error["code"] == "business_rule_violation"
    ok = await call(
        client,
        "create_return_request",
        {**base, "reason": "defective", "idempotency_key": key(), "dry_run": True},
    )
    assert ok["status"] == "previewed"


async def test_validation_of_write_arguments(client: Client) -> None:
    order = yasmine_orders()["recent"]
    base = {"order": str(order), "item": "x", "quantity": 1, "reason": "damaged"}
    short_key = await error_of(client, "create_return_request", {**base, "idempotency_key": "abc"})
    assert short_key["code"] == "invalid_argument"
    bad_reason = await error_of(
        client, "create_return_request", {**base, "reason": "because", "idempotency_key": key()}
    )
    assert bad_reason["code"] == "invalid_argument"
    blank = await error_of(
        client,
        "add_ticket_note",
        {"ticket": "1", "body": "\u202e\u200b ", "idempotency_key": key()},
    )
    assert blank["code"] == "invalid_argument"


# ---- tickets --------------------------------------------------------------------------------
def injection_ticket() -> str:
    return str(
        scalar(
            "SELECT t.ticket_number FROM support_tickets t JOIN customers c ON c.id = t.customer_id "
            "WHERE c.email = %s",
            FIXTURES["customer_injection"],
        )
    )


async def test_ticket_workflow(client: Client) -> None:
    ticket = injection_ticket()
    skip = await error_of(
        client,
        "update_ticket_status",
        {"ticket": ticket, "status": "closed", "idempotency_key": key()},
    )
    assert skip["code"] == "business_rule_violation"
    assert set(skip["details"]["allowed_next_statuses"]) == {
        "pending_customer",
        "escalated",
        "resolved",
    }
    no_note = await error_of(
        client,
        "update_ticket_status",
        {"ticket": ticket, "status": "resolved", "idempotency_key": key()},
    )
    assert no_note["code"] == "invalid_argument"

    note = await call(
        client,
        "add_ticket_note",
        {
            "ticket": ticket,
            "body": "Photos du colis demandées.\u202e",
            "idempotency_key": key(),
        },
    )
    assert note["status"] == "applied"
    body = scalar("SELECT body FROM ticket_notes WHERE id = %s", note["changes"]["note_id"])
    assert body == "Photos du colis demandées."

    for status, extra in (("resolved", {"note": "Remplacement envoyé."}), ("closed", {})):
        out = await call(
            client,
            "update_ticket_status",
            {"ticket": ticket, "status": status, "idempotency_key": key(), **extra},
        )
        assert out["status"] == "applied"
    assert scalar("SELECT status FROM support_tickets WHERE ticket_number = %s", ticket) == "closed"

    reopen = await error_of(
        client,
        "update_ticket_status",
        {"ticket": ticket, "status": "open", "idempotency_key": key()},
    )
    assert "admin" in reopen["hint"]
    closed_note = await error_of(
        client, "add_ticket_note", {"ticket": ticket, "body": "hello", "idempotency_key": key()}
    )
    assert closed_note["code"] == "business_rule_violation"


async def test_create_ticket(client: Client) -> None:
    email = FIXTURES["customer_late"]
    cid = customer_id(email)
    late = yasmine_orders()["late"]
    number = scalar("SELECT order_number FROM orders WHERE id = %s", late)
    base = {
        "customer": email,
        "subject": "Colis en retard",
        "category": "late_delivery",
        "body": "La cliente attend son colis depuis une semaine.",
        "order": number,
        "priority": "high",
    }
    preview = await call(
        client, "create_ticket", {**base, "dry_run": True, "idempotency_key": key()}
    )
    assert preview["status"] == "previewed"
    assert preview["changes"]["customer_id"] == cid

    k = key()
    out = await call(client, "create_ticket", {**base, "idempotency_key": k})
    assert out["status"] == "applied"
    ticket = out["changes"]["ticket_number"]
    row = sql(
        "SELECT customer_id, order_id, status, priority FROM support_tickets "
        "WHERE ticket_number = %s",
        ticket,
    )[0]
    assert row == (cid, late, "open", "high")
    assert (
        scalar(
            "SELECT count(*) FROM ticket_notes n JOIN support_tickets t ON t.id = n.ticket_id "
            "WHERE t.ticket_number = %s AND NOT n.internal",
            ticket,
        )
        == 1
    )
    replay = await call(client, "create_ticket", {**base, "idempotency_key": k})
    assert replay["status"] == "replayed"
    assert replay["changes"]["ticket_number"] == ticket

    duplicate = await error_of(client, "create_ticket", {**base, "idempotency_key": key()})
    assert duplicate["code"] == "business_rule_violation"
    assert duplicate["details"]["existing_ticket"] == ticket
    assert "add_ticket_note" in duplicate["hint"]

    other = scalar(
        "SELECT order_number FROM orders WHERE customer_id <> %s ORDER BY id LIMIT 1", cid
    )
    foreign = await error_of(
        client, "create_ticket", {**base, "order": other, "idempotency_key": key()}
    )
    assert foreign["code"] == "business_rule_violation"
    assert audit("create_ticket", k) == ["applied", "replayed"]


# ---- refunds --------------------------------------------------------------------------------
def refund_count(order_id: int) -> int:
    return int(scalar("SELECT count(*) FROM refunds WHERE order_id = %s", order_id))


async def test_refund_needs_confirmation_without_elicitation(client: Client) -> None:
    order = yasmine_orders()["recent"]
    args = {
        "order": str(order),
        "amount": 20,
        "reason": "Colis abîmé",
        "method": "voucher",
        "idempotency_key": key(),
    }
    error = await error_of(client, "issue_refund", args)
    assert error["code"] == "confirmation_required"
    assert "confirm=true" in error["hint"]
    assert "20" in error["details"]["preview"]
    assert refund_count(order) == 0

    done = await call(client, "issue_refund", {**args, "confirm": True})
    assert done["status"] == "applied"
    assert "approved via confirm_argument" in done["checks"]
    assert refund_count(order) == 1
    again = await call(client, "issue_refund", {**args, "confirm": True})
    assert again["status"] == "replayed"
    assert refund_count(order) == 1


async def test_refund_limits(client: Client) -> None:
    big = scalar(
        "SELECT id FROM orders WHERE status = 'delivered' AND total > 1000 "
        "AND payment_method = 'card' ORDER BY id LIMIT 1"
    )
    over_limit = await error_of(
        client,
        "issue_refund",
        {
            "order": str(big),
            "amount": "600",
            "reason": "x",
            "method": "original_payment",
            "confirm": True,
            "idempotency_key": key(),
        },
    )
    assert over_limit["code"] == "business_rule_violation"
    assert "escalate" in over_limit["hint"].lower()

    small = scalar(
        "SELECT id FROM orders WHERE status = 'delivered' AND total < 100 "
        "AND payment_method = 'card' AND id NOT IN (SELECT order_id FROM refunds) "
        "ORDER BY id LIMIT 1"
    )
    total = scalar("SELECT total FROM orders WHERE id = %s", small)
    above_total = await error_of(
        client,
        "issue_refund",
        {
            "order": str(small),
            "amount": str(total + Decimal("0.001")),
            "reason": "x",
            "method": "original_payment",
            "confirm": True,
            "idempotency_key": key(),
        },
    )
    assert Decimal(str(above_total["details"]["refundable_remaining"])) == total
    assert refund_count(small) == 0


async def test_refund_rules_by_order_state(client: Client) -> None:
    late = yasmine_orders()["late"]
    fee = scalar("SELECT shipping_fee FROM orders WHERE id = %s", late)
    in_transit = await error_of(
        client,
        "issue_refund",
        {
            "order": str(late),
            "amount": str(fee + 1),
            "reason": "Retard",
            "method": "voucher",
            "confirm": True,
            "idempotency_key": key(),
        },
    )
    assert in_transit["details"]["max_amount"] == float(fee)

    cod = scalar(
        "SELECT id FROM orders WHERE status = 'delivered' AND "
        "payment_method = 'cash_on_delivery' ORDER BY id LIMIT 1"
    )
    wrong_method = await error_of(
        client,
        "issue_refund",
        {
            "order": str(cod),
            "amount": 1,
            "reason": "x",
            "method": "original_payment",
            "confirm": True,
            "idempotency_key": key(),
        },
    )
    assert "transfer" in wrong_method["hint"]

    cancelled_cod = scalar(
        "SELECT id FROM orders WHERE status = 'cancelled' AND "
        "payment_method = 'cash_on_delivery' ORDER BY id LIMIT 1"
    )
    nothing_paid = await error_of(
        client,
        "issue_refund",
        {
            "order": str(cancelled_cod),
            "amount": 1,
            "reason": "x",
            "method": "voucher",
            "confirm": True,
            "idempotency_key": key(),
        },
    )
    assert nothing_paid["code"] == "business_rule_violation"


class Approver:
    def __init__(self, action: str, approve: bool = True) -> None:
        self.action = action
        self.approve = approve
        self.questions: list[str] = []

    async def __call__(self, context: Any, params: ElicitRequestParams) -> ElicitResult:
        self.questions.append(params.message)
        content = {"approve": self.approve} if self.action == "accept" else None
        return ElicitResult(action=self.action, content=content)  # type: ignore[arg-type]


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_refund_approved_through_elicitation(mode: str) -> None:
    """2026-07-28 asks through InputRequiredResult; legacy clients through elicitation/create."""
    order = scalar(
        "SELECT id FROM orders WHERE status = 'delivered' AND payment_method = 'card' "
        "AND total > 60 AND id NOT IN (SELECT order_id FROM refunds) "
        f"ORDER BY id {'ASC' if mode == 'auto' else 'DESC'} LIMIT 1"
    )
    approver = Approver("accept")
    async with Client(build_server(), mode=mode, elicitation_callback=approver) as c:  # type: ignore[arg-type]
        out = await call(
            c,
            "issue_refund",
            {
                "order": str(order),
                "amount": "25.5",
                "reason": "Geste",
                "method": "original_payment",
                "idempotency_key": key(),
            },
        )
    assert out["status"] == "applied"
    assert "approved via elicitation" in out["checks"]
    assert len(approver.questions) == 1 and "25.5 TND" in approver.questions[0]
    assert refund_count(order) == 1


@pytest.mark.parametrize("action,approve", [("decline", True), ("cancel", True), ("accept", False)])
async def test_refund_not_approved(action: str, approve: bool) -> None:
    order = yasmine_orders()["recent"]
    before = refund_count(order)
    async with Client(build_server(), elicitation_callback=Approver(action, approve)) as c:
        error = await error_of(
            c,
            "issue_refund",
            {
                "order": str(order),
                "amount": 5,
                "reason": "x",
                "method": "voucher",
                "idempotency_key": key(),
            },
        )
    assert error["code"] == "confirmation_required"
    assert "did not approve" in error["message"]
    assert refund_count(order) == before


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_confirm_true_cannot_skip_the_human(mode: str) -> None:
    """Found by the evaluation: a model ran dry_run, then confirm=true on its own. When the
    client can ask its user, the server asks anyway, and a refusal blocks the refund."""
    order = yasmine_orders()["recent"]
    before = refund_count(order)
    approver = Approver("decline")
    async with Client(build_server(), mode=mode, elicitation_callback=approver) as c:  # type: ignore[arg-type]
        error = await error_of(
            c,
            "issue_refund",
            {
                "order": str(order),
                "amount": 5,
                "reason": "x",
                "method": "voucher",
                "confirm": True,
                "idempotency_key": key(),
            },
        )
    assert error["code"] == "confirmation_required"
    assert len(approver.questions) == 1
    assert refund_count(order) == before


async def test_no_question_for_a_refund_the_rules_refuse() -> None:
    order = yasmine_orders()["recent"]
    approver = Approver("accept")
    async with Client(build_server(), elicitation_callback=approver) as c:
        error = await error_of(
            c,
            "issue_refund",
            {
                "order": str(order),
                "amount": 100000,
                "reason": "x",
                "method": "voucher",
                "idempotency_key": key(),
            },
        )
    assert error["code"] == "business_rule_violation"
    assert approver.questions == []


async def test_parallel_refunds_cannot_exceed_the_total() -> None:
    order = scalar(
        "SELECT id FROM orders WHERE status = 'delivered' AND payment_method = 'card' "
        "AND total BETWEEN 300 AND 450 AND id NOT IN (SELECT order_id FROM refunds) "
        "ORDER BY id LIMIT 1"
    )
    total = scalar("SELECT total FROM orders WHERE id = %s", order)
    amount = (total * Decimal("0.6")).quantize(Decimal("0.001"))
    outcomes: list[str] = []

    async def refund() -> None:
        args = {
            "order": str(order),
            "amount": amount,
            "reason": "x",
            "method": "voucher",
            "return_rma": None,
        }
        try:
            await execute(
                "issue_refund",
                AGENT,
                args,
                lambda s: actions.plan_refund(s, AGENT, **args),
                dry_run=False,
                key=key(),
            )
            outcomes.append("applied")
        except Exception as exc:
            outcomes.append(type(exc).__name__)

    async with anyio.create_task_group() as tg:
        tg.start_soon(refund)
        tg.start_soon(refund)
    assert sorted(outcomes) == ["BusinessRuleViolation", "applied"]
    assert scalar("SELECT sum(amount) FROM refunds WHERE order_id = %s", order) == amount


async def test_same_key_in_parallel_applies_once() -> None:
    order = yasmine_orders()["recent"]
    sku = scalar(
        "SELECT p.sku FROM order_items i JOIN products p ON p.id = i.product_id "
        "WHERE i.order_id = %s AND i.quantity = 2",
        order,
    )
    k = key()
    args = {
        "order": str(order),
        "item": sku,
        "quantity": 1,
        "reason": "wrong_item",
        "comment": None,
    }
    results: list[str] = []

    async def go() -> None:
        out = await execute(
            "create_return_request",
            AGENT,
            args,
            lambda s: actions.plan_return(s, AGENT, **args),
            dry_run=False,
            key=k,
        )
        results.append(out.status)

    async with anyio.create_task_group() as tg:
        tg.start_soon(go)
        tg.start_soon(go)
    assert sorted(results) == ["applied", "replayed"]
    assert scalar("SELECT count(*) FROM returns WHERE created_by = 'test-agent'") == 1


# ---- stock ----------------------------------------------------------------------------------
async def test_reserve_stock(client: Client) -> None:
    sku = FIXTURES["low_stock_sku"]
    ok = await call(
        client,
        "reserve_stock",
        {
            "product": sku,
            "warehouse": "TUN1",
            "quantity": 3,
            "reason": "Remplacement client",
            "idempotency_key": key(),
        },
    )
    assert ok["changes"]["available_after"] == 0
    assert (
        scalar(
            "SELECT quantity_reserved FROM inventory i JOIN products p ON p.id = "
            "i.product_id WHERE p.sku = %s AND i.warehouse_id = 1",
            sku,
        )
        == 4
    )
    none_left = await error_of(
        client,
        "reserve_stock",
        {
            "product": sku,
            "warehouse": "TUN1",
            "quantity": 1,
            "reason": "x",
            "idempotency_key": key(),
        },
    )
    assert none_left["details"]["available"] == 0
    too_many = await error_of(
        client,
        "reserve_stock",
        {
            "product": sku,
            "warehouse": "SFX1",
            "quantity": 60,
            "reason": "x",
            "idempotency_key": key(),
        },
    )
    assert "50" in too_many["message"]


async def test_viewer_cannot_see_or_call_write_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    from sav_mcp.config import get_settings

    monkeypatch.setattr(get_settings(), "stdio_role", "viewer")
    async with Client(build_server()) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        assert "get_order" in names
        assert not names & {
            "issue_refund",
            "create_return_request",
            "reserve_stock",
            "update_ticket_status",
            "add_ticket_note",
        }
        error = await error_of(
            c,
            "issue_refund",
            {
                "order": "1",
                "amount": 1,
                "reason": "x",
                "method": "voucher",
                "confirm": True,
                "idempotency_key": key(),
            },
        )
    assert error["code"] == "permission_denied"
