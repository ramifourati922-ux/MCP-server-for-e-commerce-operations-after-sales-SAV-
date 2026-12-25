"""Order reads: detail, filtered lists, shipment tracking."""

from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from sav_mcp import clock
from sav_mcp.config import get_settings
from sav_mcp.db.models import (
    Order,
    OrderItem,
    ReturnStatus,
    Shipment,
    SupportTicket,
)
from sav_mcp.errors import InvalidArgument, NotFound
from sav_mcp.schemas import (
    OrderDetail,
    OrderLine,
    OrderList,
    OrderSummary,
    RefundOut,
    ReturnOut,
    ShipmentOut,
    ShipmentTracking,
    TrackingEvent,
)
from sav_mcp.services.common import late_condition, lateness, parse_order_ref, resolve_city

ORDER_STATUSES = ("pending", "shipped", "delivered", "returned", "cancelled")


async def load_order(session: AsyncSession, ref: str | int, *, for_update: bool = False) -> Order:
    query = (
        select(Order)
        .where(Order.id == parse_order_ref(ref))
        .options(
            selectinload(Order.items).selectinload(OrderItem.product),
            selectinload(Order.shipments).selectinload(Shipment.warehouse),
            selectinload(Order.returns),
            selectinload(Order.refunds),
            selectinload(Order.customer),
        )
    )
    if for_update:
        query = query.with_for_update(of=Order)
    order = await session.scalar(query)
    if order is None:
        raise NotFound(
            f"No order {ref}.",
            hint="Check the number, or use list_orders / search_customers to find it.",
        )
    return order


def summary(order: Order) -> OrderSummary:
    late, days = lateness(order.status, order.promised_delivery_date, order.delivered_at)
    return OrderSummary(
        id=order.id,
        order_number=order.order_number,
        customer_id=order.customer_id,
        status=order.status,
        created_at=order.created_at,
        shipping_city=order.shipping_city,
        total=order.total,
        promised_delivery_date=order.promised_delivery_date,
        delivered_at=order.delivered_at,
        is_late=late,
        days_late=days,
    )


def returned_quantities(order: Order) -> dict[int, int]:
    counts: dict[int, int] = {}
    for ret in order.returns:
        if ret.status != ReturnStatus.REJECTED:
            counts[ret.order_item_id] = counts.get(ret.order_item_id, 0) + ret.quantity
    return counts


def refunded_total(order: Order) -> Decimal:
    return sum((r.amount for r in order.refunds if r.status != "failed"), Decimal("0.000"))


def return_deadline(order: Order) -> date | None:
    if order.delivered_at is None:
        return None
    return order.delivered_at.date() + timedelta(days=get_settings().return_window_days)


def shipment_out(shipment: Shipment) -> ShipmentOut:
    return ShipmentOut(
        carrier=shipment.carrier,
        tracking_number=shipment.tracking_number,
        status=shipment.status,
        warehouse=shipment.warehouse.code,
        shipped_at=shipment.shipped_at,
        estimated_delivery=shipment.estimated_delivery,
        delivered_at=shipment.delivered_at,
        last_event=shipment.last_event,
    )


async def get_order(session: AsyncSession, ref: str | int) -> OrderDetail:
    order = await load_order(session, ref)
    returned = returned_quantities(order)
    refunded = refunded_total(order)
    tickets = (
        await session.scalars(
            select(SupportTicket.ticket_number).where(SupportTicket.order_id == order.id)
        )
    ).all()
    return OrderDetail(
        **summary(order).model_dump(),
        customer_name=order.customer.full_name,
        payment_method=order.payment_method,
        subtotal=order.subtotal,
        shipping_fee=order.shipping_fee,
        cancelled_at=order.cancelled_at,
        items=[
            OrderLine(
                order_item_id=i.id,
                sku=i.product.sku,
                product_name=i.product.name,
                category=i.product.category,
                quantity=i.quantity,
                unit_price=i.unit_price,
                line_total=i.line_total,
                returned_quantity=returned.get(i.id, 0),
            )
            for i in order.items
        ],
        shipments=[shipment_out(s) for s in order.shipments],
        returns=[ReturnOut.model_validate(r) for r in order.returns],
        refunds=[RefundOut.model_validate(r) for r in order.refunds],
        refunded_total=refunded,
        refundable_remaining=order.total - refunded,
        return_deadline=return_deadline(order),
        tickets=list(tickets),
    )


async def list_orders(
    session: AsyncSession,
    *,
    status: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    city: str | None = None,
    customer_id: int | None = None,
    late_only: bool = False,
    limit: int = 20,
    offset: int = 0,
) -> OrderList:
    if status is not None and status not in ORDER_STATUSES:
        raise InvalidArgument(
            f"Unknown status '{status}'.", hint=f"Use one of: {', '.join(ORDER_STATUSES)}."
        )
    if date_from and date_to and date_from > date_to:
        raise InvalidArgument("date_from is after date_to.", hint="Swap the two dates.")
    filters = []
    if status:
        filters.append(Order.status == status)
    if date_from:
        filters.append(Order.created_at >= clock.day_start(date_from))
    if date_to:
        filters.append(Order.created_at < clock.day_end(date_to))
    if city:
        filters.append(Order.shipping_city == await resolve_city(session, city))
    if customer_id is not None:
        filters.append(Order.customer_id == customer_id)
    if late_only:
        filters.append(late_condition(clock.today()))

    total = await session.scalar(select(func.count()).select_from(Order).where(*filters)) or 0
    rows = (
        await session.scalars(
            select(Order)
            .where(*filters)
            .order_by(Order.created_at.desc(), Order.id.desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()
    next_offset = offset + limit if offset + limit < total else None
    return OrderList(
        orders=[summary(o) for o in rows],
        total=total,
        limit=limit,
        offset=offset,
        next_offset=next_offset,
    )


async def track_shipment(session: AsyncSession, ref: str) -> ShipmentTracking:
    """By order reference or carrier tracking number."""
    ref = ref.strip()
    if ref.upper().startswith("TN") and len(ref) > 8:
        order_id = await session.scalar(
            select(Shipment.order_id).where(Shipment.tracking_number == ref.upper())
        )
        if order_id is None:
            raise NotFound(f"No shipment with tracking number {ref}.")
        ref = str(order_id)
    order = await load_order(session, ref)
    late, days = lateness(order.status, order.promised_delivery_date, order.delivered_at)
    timeline = [TrackingEvent(at=order.created_at, event="Commande passée / order placed")]
    if order.cancelled_at:
        timeline.append(TrackingEvent(at=order.cancelled_at, event="Commande annulée / cancelled"))
    for s in order.shipments:
        if s.shipped_at:
            timeline.append(
                TrackingEvent(
                    at=s.shipped_at, event=f"Expédié par {s.carrier} depuis {s.warehouse.code}"
                )
            )
        timeline.append(
            TrackingEvent(at=s.delivered_at or s.estimated_delivery, event=s.last_event)
        )
    return ShipmentTracking(
        order_number=order.order_number,
        order_status=order.status,
        shipping_city=order.shipping_city,
        promised_delivery_date=order.promised_delivery_date,
        is_late=late,
        days_late=days,
        shipments=[shipment_out(s) for s in order.shipments],
        timeline=timeline,
    )
