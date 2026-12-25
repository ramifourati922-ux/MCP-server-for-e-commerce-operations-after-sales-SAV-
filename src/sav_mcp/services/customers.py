"""Customer reads. Contact details are masked unless an admin asks for them, and that is audited."""

import re

from sqlalchemy import ColumnElement, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from sav_mcp.actor import Actor
from sav_mcp.db.models import Customer, Order, OrderStatus, SupportTicket, TicketStatus
from sav_mcp.errors import InvalidArgument, NotFound
from sav_mcp.masking import mask_address, mask_email, mask_phone
from sav_mcp.schemas import CustomerDetail, CustomerSearchResult, CustomerStats, CustomerSummary
from sav_mcp.services.common import resolve_city
from sav_mcp.services.orders import summary


def like(word: str) -> str:
    escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def to_summary(c: Customer, masked: bool = True) -> CustomerSummary:
    return CustomerSummary(
        id=c.id,
        full_name=c.full_name,
        email=mask_email(c.email) if masked else c.email,
        phone=mask_phone(c.phone) if masked else c.phone,
        city=c.city,
        segment=c.segment,
    )


async def search_customers(
    session: AsyncSession, query: str, city: str | None = None, limit: int = 10
) -> CustomerSearchResult:
    """Name words, a full or partial email, the last digits of a phone, or a customer id."""
    query = query.strip()
    if len(query) < 2:
        raise InvalidArgument("The search text needs at least 2 characters.")
    digits = re.sub(r"\D", "", query)
    conditions: list[ColumnElement[bool]] = []
    if "@" in query:
        conditions.append(Customer.email.ilike(like(query), escape="\\"))
    elif digits and len(digits) == len(query.replace(" ", "").replace("+", "")):
        if len(digits) >= 4:
            conditions.append(
                func.regexp_replace(Customer.phone, r"\D", "", "g").like(f"%{digits}")
            )
        conditions.append(Customer.id == int(digits[:9]))
    else:
        words = [w for w in query.split() if len(w) > 1]
        conditions.append(
            func.concat(Customer.full_name, " ", Customer.email).ilike(like(words[0]), escape="\\")
            if len(words) == 1
            else func.concat(Customer.full_name, " ").ilike(
                "%" + "%".join(like(w).strip("%") for w in words) + "%", escape="\\"
            )
        )
    where = [or_(*conditions)]
    if city:
        where.append(Customer.city == await resolve_city(session, city))
    total = await session.scalar(select(func.count()).select_from(Customer).where(*where)) or 0
    rows = (
        await session.scalars(select(Customer).where(*where).order_by(Customer.id).limit(limit))
    ).all()
    return CustomerSearchResult(customers=[to_summary(c) for c in rows], total=total)


async def find_customer(session: AsyncSession, ref: str | int) -> Customer:
    text = str(ref).strip()
    if "@" in text:
        customer = await session.scalar(select(Customer).where(Customer.email.ilike(text)))
    elif text.isdigit():
        customer = await session.get(Customer, int(text))
    else:
        raise InvalidArgument(
            f"'{ref}' is not a customer id or email.",
            hint="Use search_customers to find the customer id first.",
        )
    if customer is None:
        raise NotFound(f"No customer {ref}.", hint="Use search_customers to find the id.")
    return customer


async def get_customer(
    session: AsyncSession, ref: str | int, actor: Actor, unmask: bool = False
) -> CustomerDetail:
    if unmask:
        actor.require("admin")
    c = await find_customer(session, ref)
    not_cancelled = Order.status != OrderStatus.CANCELLED
    row = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(Order.status == OrderStatus.DELIVERED),
                func.count().filter(Order.status == OrderStatus.RETURNED),
                func.count().filter(Order.status == OrderStatus.CANCELLED),
                func.coalesce(func.sum(case((not_cancelled, Order.total), else_=0)), 0),
                func.min(Order.created_at),
                func.max(Order.created_at),
            ).where(Order.customer_id == c.id)
        )
    ).one()
    open_tickets = await session.scalar(
        select(func.count())
        .select_from(SupportTicket)
        .where(
            SupportTicket.customer_id == c.id,
            SupportTicket.status.not_in([TicketStatus.RESOLVED, TicketStatus.CLOSED]),
        )
    )
    recent = (
        await session.scalars(
            select(Order)
            .where(Order.customer_id == c.id)
            .order_by(Order.created_at.desc())
            .limit(5)
        )
    ).all()
    masked = not unmask
    return CustomerDetail(
        **to_summary(c, masked).model_dump(),
        governorate=c.governorate,
        address=mask_address(c.address, c.city) if masked else c.address,
        created_at=c.created_at,
        pii_masked=masked,
        stats=CustomerStats(
            orders=row[0],
            delivered=row[1],
            returned=row[2],
            cancelled=row[3],
            total_spent=row[4],
            first_order_at=row[5],
            last_order_at=row[6],
            open_tickets=open_tickets or 0,
        ),
        recent_orders=[summary(o) for o in recent],
    )
