"""Business rules of the write tools. Each planner reads (and locks) what it needs, refuses what
the policies forbid, and returns a Plan describing the change. Nothing is written until apply().

The rules mirror the policy resources (policy://returns, policy://refunds).
"""

from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from sav_mcp import clock
from sav_mcp.actor import Actor
from sav_mcp.config import get_settings
from sav_mcp.db.models import (
    Inventory,
    Order,
    OrderItem,
    OrderStatus,
    Refund,
    RefundStatus,
    ReservationStatus,
    Return,
    ReturnStatus,
    StockReservation,
    SupportTicket,
    TicketNote,
    TicketPriority,
    TicketStatus,
)
from sav_mcp.errors import BusinessRuleViolation, InvalidArgument, NotFound
from sav_mcp.services.common import find_product, find_ticket, parse_order_ref
from sav_mcp.services.customers import find_customer
from sav_mcp.services.orders import load_order, refunded_total, return_deadline, returned_quantities
from sav_mcp.services.stock import resolve_warehouse
from sav_mcp.services.tickets import TRANSITIONS
from sav_mcp.services.writes import Plan

RETURN_REASONS = (
    "damaged",
    "defective",
    "wrong_item",
    "not_as_described",
    "changed_mind",
    "size_issue",
)
HYGIENE_CATEGORY = "Beauté & Santé"
HYGIENE_REASONS = {"damaged", "defective", "wrong_item"}
REFUND_METHODS = ("original_payment", "transfer", "voucher")


def _item(order: Order, item: str) -> OrderItem:
    ref = item.strip()
    matches = [i for i in order.items if ref == str(i.id) or i.product.sku.lower() == ref.lower()]
    if len(matches) != 1:
        raise InvalidArgument(
            f"'{item}' does not identify one line of {order.order_number}.",
            hint="Pass the SKU or order_item_id of one line, from details.lines.",
            lines=[
                {
                    "order_item_id": i.id,
                    "sku": i.product.sku,
                    "name": i.product.name,
                    "quantity": i.quantity,
                }
                for i in order.items
            ],
        )
    return matches[0]


# ---- returns --------------------------------------------------------------------------------
async def plan_return(
    s: AsyncSession,
    actor: Actor,
    *,
    order: str,
    item: str,
    quantity: int,
    reason: str,
    comment: str | None,
) -> Plan:
    o = await load_order(s, order, for_update=True)
    if o.status not in (OrderStatus.DELIVERED, OrderStatus.RETURNED):
        raise BusinessRuleViolation(
            f"{o.order_number} is '{o.status}'; only delivered orders can be returned.",
            hint="If it is in transit, use track_shipment; a pending order can be cancelled "
            "instead.",
        )
    deadline = return_deadline(o)
    assert deadline is not None
    today = clock.today()
    if today > deadline:
        raise BusinessRuleViolation(
            f"The return window for {o.order_number} closed on {deadline} "
            f"({get_settings().return_window_days} days after delivery on "
            f"{o.delivered_at:%Y-%m-%d}).",
            hint="Do not create the return. Explain the policy to the customer (policy://returns).",
            return_deadline=deadline.isoformat(),
            days_since_delivery=(today - o.delivered_at.date()).days,  # type: ignore[union-attr]
        )
    line = _item(o, item)
    available = line.quantity - returned_quantities(o).get(line.id, 0)
    if quantity > available:
        raise BusinessRuleViolation(
            f"Only {available} unit(s) of {line.product.sku} can still be returned "
            f"(bought {line.quantity}).",
            hint="Lower the quantity." if available else "This line is already fully returned.",
        )
    if line.product.category == HYGIENE_CATEGORY and reason not in HYGIENE_REASONS:
        raise BusinessRuleViolation(
            f"{line.product.name} is a hygiene product: it can be returned only if damaged, "
            "defective or the wrong item.",
            hint="Use one of those reasons if it applies; otherwise the return is not allowed.",
        )
    changes: dict[str, Any] = {
        "order_number": o.order_number,
        "sku": line.product.sku,
        "product": line.product.name,
        "quantity": quantity,
        "reason": reason,
        "status": ReturnStatus.REQUESTED.value,
        "refund_estimate_tnd": line.unit_price * quantity,
        "return_deadline": deadline.isoformat(),
    }

    async def apply(s: AsyncSession) -> dict[str, Any]:
        ret = Return(
            rma_number="pending",
            order_id=o.id,
            order_item_id=line.id,
            quantity=quantity,
            reason=reason,
            comment=comment,
            status=ReturnStatus.REQUESTED,
            created_by=actor.subject,
            created_at=clock.now(),
        )
        s.add(ret)
        await s.flush()
        ret.rma_number = f"RMA-{ret.id:06d}"
        return {"rma_number": ret.rma_number}

    return Plan(
        summary=f"Return of {quantity} x {line.product.sku} from {o.order_number} ({reason}).",
        changes=changes,
        checks=[
            "order is delivered",
            f"within {get_settings().return_window_days} days of delivery (deadline {deadline})",
            f"quantity <= {available} returnable",
            "reason allowed for the product category",
        ],
        apply=apply,
    )


# ---- refunds --------------------------------------------------------------------------------
async def plan_refund(
    s: AsyncSession,
    actor: Actor,
    *,
    order: str,
    amount: Decimal,
    reason: str,
    method: str,
    return_rma: str | None,
) -> Plan:
    o = await load_order(s, order, for_update=True)
    already = refunded_total(o)
    remaining = o.total - already
    checks = []

    if o.status == OrderStatus.PENDING:
        raise BusinessRuleViolation(
            f"{o.order_number} is pending: nothing was paid or shipped yet.",
            hint="Cancel the order instead of refunding it.",
        )
    if o.status == OrderStatus.CANCELLED and o.payment_method == "cash_on_delivery":
        raise BusinessRuleViolation(
            f"{o.order_number} was cancelled and paid cash on delivery: the customer paid nothing.",
            hint="Do not refund. Tell the customer no payment was taken.",
        )
    if o.status == OrderStatus.SHIPPED:
        if amount > o.shipping_fee:
            raise BusinessRuleViolation(
                f"{o.order_number} is still in transit: only the shipping fee "
                f"({o.shipping_fee} TND) can be refunded now.",
                hint="Refund at most the shipping fee as a late-delivery gesture, or wait for "
                "delivery or a return.",
                max_amount=o.shipping_fee,
            )
        checks.append("in-transit order: amount <= shipping fee")
    if amount > remaining:
        raise BusinessRuleViolation(
            f"{amount} TND is more than the {remaining} TND still refundable on {o.order_number} "
            f"(total {o.total}, already refunded {already}).",
            hint="Lower the amount to at most refundable_remaining.",
            refundable_remaining=remaining,
        )
    checks.append(f"amount <= refundable remaining ({remaining} TND)")
    limit = actor.refund_limit
    if amount > limit:
        raise BusinessRuleViolation(
            f"{amount} TND is above your refund limit of {limit} TND ({actor.role}).",
            hint="Do not split the refund. Escalate the ticket (update_ticket_status -> escalated) "
            "so finance can handle it.",
            limit=limit,
        )
    checks.append(f"amount <= {actor.role} limit ({limit} TND)")
    if method == "original_payment" and o.payment_method != "card":
        raise BusinessRuleViolation(
            f"{o.order_number} was paid cash on delivery; there is no card to refund.",
            hint="Use method 'transfer' or 'voucher'.",
        )
    checks.append("method compatible with payment")

    ret: Return | None = None
    if return_rma:
        ret = next(
            (r for r in o.returns if r.rma_number.upper() == return_rma.strip().upper()), None
        )
        if ret is None:
            raise NotFound(
                f"{return_rma} is not a return of {o.order_number}.",
                hint="Check the RMA number with get_order.",
            )
        if ret.status in (ReturnStatus.REJECTED, ReturnStatus.REFUNDED):
            raise BusinessRuleViolation(f"{ret.rma_number} is already {ret.status}.")
        checks.append(f"{ret.rma_number} is open")

    changes = {
        "order_number": o.order_number,
        "customer": o.customer.full_name,
        "amount_tnd": amount,
        "method": method,
        "reason": reason,
        "return": ret.rma_number if ret else None,
        "refunded_after_tnd": already + amount,
        "refundable_remaining_after_tnd": remaining - amount,
    }

    async def apply(s: AsyncSession) -> dict[str, Any]:
        refund = Refund(
            order_id=o.id,
            return_id=ret.id if ret else None,
            amount=amount,
            reason=reason,
            method=method,
            status=RefundStatus.COMPLETED,
            created_by=actor.subject,
            created_at=clock.now(),
        )
        s.add(refund)
        if ret is not None:
            ret.status = ReturnStatus.REFUNDED
        await s.flush()
        return {"refund_id": refund.id}

    return Plan(
        summary=f"Refund {amount} TND to {o.customer.full_name} on {o.order_number} by {method}.",
        changes=changes,
        checks=checks,
        apply=apply,
    )


async def describe_refund(s: AsyncSession, order: str, amount: Decimal, method: str) -> str:
    """The question shown to the human approving a refund."""
    o = await s.scalar(select(Order).where(Order.id == parse_order_ref(order)))
    if o is None:
        return f"Approve a refund of {amount} TND on order {order}?"
    await s.refresh(o, ["customer"])
    return (
        f"Approve a refund of {amount} TND to {o.customer.full_name} for order "
        f"{o.order_number} (total {o.total} TND), paid back by {method}?"
    )


# ---- tickets --------------------------------------------------------------------------------
async def plan_ticket_status(
    s: AsyncSession, actor: Actor, *, ticket: str, status: str, note: str | None
) -> Plan:
    t = await find_ticket(s, ticket)
    await s.refresh(t, with_for_update=True)
    if status == t.status:
        raise InvalidArgument(f"{t.ticket_number} is already '{status}'.")
    allowed = TRANSITIONS[t.status]
    reopen_closed = t.status == TicketStatus.CLOSED and status == TicketStatus.OPEN
    if status not in allowed and not (reopen_closed and actor.can("admin")):
        raise BusinessRuleViolation(
            f"A ticket cannot go from '{t.status}' to '{status}'.",
            hint=(
                f"Allowed next statuses: {', '.join(allowed)}."
                if allowed
                else "A closed ticket can only be reopened by an admin."
            ),
            allowed_next_statuses=list(allowed),
        )
    if status == TicketStatus.RESOLVED and not note:
        raise InvalidArgument(
            "Resolving a ticket needs a resolution note.",
            hint="Call again with `note` saying how it was resolved.",
        )
    old = t.status

    async def apply(s: AsyncSession) -> dict[str, Any]:
        now = clock.now()
        t.status = status
        t.updated_at = now
        if note:
            s.add(
                TicketNote(
                    ticket_id=t.id,
                    author_type="agent",
                    author=actor.subject,
                    body=f"[{old} -> {status}] {note}",
                    internal=True,
                    created_at=now,
                )
            )
        return {}

    return Plan(
        summary=f"{t.ticket_number}: {old} -> {status}.",
        changes={"ticket_number": t.ticket_number, "from": old, "to": status, "note": note},
        checks=[f"transition {old} -> {status} allowed"],
        apply=apply,
    )


async def plan_ticket_note(
    s: AsyncSession, actor: Actor, *, ticket: str, body: str, internal: bool
) -> Plan:
    t = await find_ticket(s, ticket)
    if t.status == TicketStatus.CLOSED:
        raise BusinessRuleViolation(
            f"{t.ticket_number} is closed.",
            hint="Ask an admin to reopen it, or open a new ticket.",
        )

    async def apply(s: AsyncSession) -> dict[str, Any]:
        now = clock.now()
        note = TicketNote(
            ticket_id=t.id,
            author_type="agent",
            author=actor.subject,
            body=body,
            internal=internal,
            created_at=now,
        )
        s.add(note)
        t.updated_at = now
        await s.flush()
        return {"note_id": note.id}

    return Plan(
        summary=f"{'Internal' if internal else 'Customer-visible'} note on {t.ticket_number}.",
        changes={"ticket_number": t.ticket_number, "internal": internal, "characters": len(body)},
        checks=["ticket is not closed"],
        apply=apply,
    )


TICKET_CATEGORIES = ("late_delivery", "damaged", "wrong_item", "refund", "return", "other")
TICKET_CHANNELS = ("email", "phone", "chat", "facebook")
ACTIVE_TICKET = (TicketStatus.OPEN, TicketStatus.PENDING_CUSTOMER, TicketStatus.ESCALATED)


async def plan_ticket(
    s: AsyncSession,
    actor: Actor,
    *,
    customer: str,
    subject: str,
    category: str,
    body: str,
    order: str | None,
    priority: str,
    channel: str,
) -> Plan:
    c = await find_customer(s, customer)
    o: Order | None = None
    if order:
        o = await load_order(s, order)
        if o.customer_id != c.id:
            raise BusinessRuleViolation(
                f"{o.order_number} does not belong to customer {c.id}.",
                hint="Check the order number with list_orders for this customer.",
            )
        duplicate = await s.scalar(
            select(SupportTicket.ticket_number).where(
                SupportTicket.order_id == o.id,
                SupportTicket.category == category,
                SupportTicket.status.in_([str(x) for x in ACTIVE_TICKET]),
            )
        )
        if duplicate:
            raise BusinessRuleViolation(
                f"{duplicate} is already open for {o.order_number} ({category}).",
                hint=f"Add a note to {duplicate} with add_ticket_note instead of opening another.",
                existing_ticket=duplicate,
            )
    if priority not in {str(p) for p in TicketPriority}:
        raise InvalidArgument(f"Unknown priority '{priority}'.")

    async def apply(s: AsyncSession) -> dict[str, Any]:
        now = clock.now()
        new_id = await s.scalar(
            text("SELECT nextval(pg_get_serial_sequence('support_tickets', 'id'))")
        )
        number = f"TCK-{new_id:06d}"
        ticket = SupportTicket(
            id=new_id,
            ticket_number=number,
            customer_id=c.id,
            order_id=o.id if o else None,
            subject=subject,
            category=category,
            channel=channel,
            priority=priority,
            status=TicketStatus.OPEN,
            created_at=now,
            updated_at=now,
        )
        s.add(ticket)
        await s.flush()
        s.add(
            TicketNote(
                ticket_id=new_id,
                author_type="agent",
                author=actor.subject,
                body=body,
                internal=False,
                created_at=now,
            )
        )
        await s.flush()
        return {"ticket_number": number, "status": "open"}

    checks = ["customer exists"]
    if o:
        checks += ["order belongs to the customer", "no open ticket for this order and category"]
    return Plan(
        summary=f"Open a {priority} {category} ticket for customer {c.id}"
        + (f" about {o.order_number}." if o else "."),
        changes={
            "customer_id": c.id,
            "order_number": o.order_number if o else None,
            "subject": subject,
            "category": category,
            "priority": priority,
            "channel": channel,
        },
        checks=checks,
        apply=apply,
    )


# ---- stock ----------------------------------------------------------------------------------
async def plan_reservation(
    s: AsyncSession,
    actor: Actor,
    *,
    product: str,
    warehouse: str,
    quantity: int,
    reason: str,
    order: str | None,
) -> Plan:
    settings = get_settings()
    if quantity > settings.max_reservation_qty:
        raise BusinessRuleViolation(
            f"At most {settings.max_reservation_qty} units can be reserved at once.",
            hint="Reserve less, or ask the warehouse manager for a bulk allocation.",
        )
    products = await find_product(s, product)
    if len(products) != 1:
        raise InvalidArgument(
            f"'{product}' matches {len(products)} products.",
            hint="Pass the exact SKU.",
            candidates=[p.sku for p in products],
        )
    p = products[0]
    if not p.active:
        raise BusinessRuleViolation(f"{p.sku} is discontinued and cannot be reserved.")
    wh = await resolve_warehouse(s, warehouse)
    inv = await s.scalar(
        select(Inventory)
        .where(Inventory.product_id == p.id, Inventory.warehouse_id == wh.id)
        .with_for_update()
    )
    available = inv.quantity_on_hand - inv.quantity_reserved if inv else 0
    if inv is None or quantity > available:
        raise BusinessRuleViolation(
            f"Only {available} unit(s) of {p.sku} are available in {wh.code}.",
            hint="Reserve at most the available quantity, or check other warehouses with "
            "check_stock.",
            available=available,
        )
    order_id = None
    if order:
        order_id = parse_order_ref(order)
        if await s.get(Order, order_id) is None:
            raise NotFound(f"No order {order}.")
    expires = clock.now() + timedelta(minutes=settings.reservation_ttl_minutes)

    async def apply(s: AsyncSession) -> dict[str, Any]:
        assert inv is not None
        inv.quantity_reserved += quantity
        reservation = StockReservation(
            product_id=p.id,
            warehouse_id=wh.id,
            order_id=order_id,
            quantity=quantity,
            status=ReservationStatus.ACTIVE,
            reason=reason,
            created_by=actor.subject,
            created_at=clock.now(),
            expires_at=expires,
        )
        s.add(reservation)
        await s.flush()
        return {"reservation_id": reservation.id}

    return Plan(
        summary=f"Reserve {quantity} x {p.sku} in {wh.code} until {expires:%Y-%m-%d %H:%M} UTC.",
        changes={
            "sku": p.sku,
            "warehouse": wh.code,
            "quantity": quantity,
            "available_before": available,
            "available_after": available - quantity,
            "expires_at": expires.isoformat(),
        },
        checks=[
            "product active",
            f"quantity <= {available} available",
            f"quantity <= {settings.max_reservation_qty} per reservation",
        ],
        apply=apply,
    )
