"""Ticket reads and the status workflow shared with the write tools."""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from sav_mcp.db.models import Order, SupportTicket, TicketStatus
from sav_mcp.errors import InvalidArgument
from sav_mcp.schemas import TicketDetail, TicketList, TicketNoteOut, TicketSummary
from sav_mcp.services.common import find_ticket, parse_order_ref

# Allowed moves. Reopening a closed ticket is reserved to admins (see update_ticket_status).
TRANSITIONS: dict[str, tuple[str, ...]] = {
    TicketStatus.OPEN: ("pending_customer", "escalated", "resolved"),
    TicketStatus.PENDING_CUSTOMER: ("open", "escalated", "resolved"),
    TicketStatus.ESCALATED: ("open", "pending_customer", "resolved"),
    TicketStatus.RESOLVED: ("closed", "open"),
    TicketStatus.CLOSED: (),
}
TICKET_STATUSES = tuple(s.value for s in TicketStatus)


async def get_ticket(session: AsyncSession, ref: str | int) -> TicketDetail:
    ticket = await find_ticket(session, ref)
    await session.refresh(ticket, ["notes", "customer"])
    order_number = None
    if ticket.order_id:
        order_number = await session.scalar(
            select(Order.order_number).where(Order.id == ticket.order_id)
        )
    return TicketDetail(
        ticket_number=ticket.ticket_number,
        status=ticket.status,
        priority=ticket.priority,
        category=ticket.category,
        channel=ticket.channel,
        subject=ticket.subject,
        customer_id=ticket.customer_id,
        customer_name=ticket.customer.full_name,
        order_number=order_number,
        created_at=ticket.created_at,
        updated_at=ticket.updated_at,
        notes=[TicketNoteOut.model_validate(n) for n in ticket.notes],
        allowed_next_statuses=list(TRANSITIONS[ticket.status]),
    )


async def list_tickets(
    session: AsyncSession,
    *,
    status: str | None = None,
    customer_id: int | None = None,
    order: str | None = None,
    priority: str | None = None,
    limit: int = 20,
) -> TicketList:
    if status is not None and status not in TICKET_STATUSES:
        raise InvalidArgument(
            f"Unknown status '{status}'.", hint=f"Use one of: {', '.join(TICKET_STATUSES)}."
        )
    filters = []
    if status:
        filters.append(SupportTicket.status == status)
    if customer_id is not None:
        filters.append(SupportTicket.customer_id == customer_id)
    if order:
        filters.append(SupportTicket.order_id == parse_order_ref(order))
    if priority:
        filters.append(SupportTicket.priority == priority)
    total = (
        await session.scalar(select(func.count()).select_from(SupportTicket).where(*filters)) or 0
    )
    rows = (
        await session.execute(
            select(SupportTicket, Order.order_number)
            .outerjoin(Order, Order.id == SupportTicket.order_id)
            .where(*filters)
            .options(selectinload(SupportTicket.customer))
            .order_by(SupportTicket.updated_at.desc())
            .limit(limit)
        )
    ).all()
    return TicketList(
        tickets=[
            TicketSummary(
                ticket_number=t.ticket_number,
                status=t.status,
                priority=t.priority,
                category=t.category,
                subject=t.subject,
                customer_id=t.customer_id,
                order_number=number,
                updated_at=t.updated_at,
            )
            for t, number in rows
        ],
        total=total,
    )
