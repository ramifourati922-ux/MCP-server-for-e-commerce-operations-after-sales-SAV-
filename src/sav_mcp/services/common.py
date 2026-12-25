"""Lookups shared by the services: references, cities, lateness."""

import re
import unicodedata
from datetime import date, datetime

from sqlalchemy import ColumnElement, Date, and_, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from sav_mcp import clock
from sav_mcp.db.models import Customer, Order, OrderStatus, Product, SupportTicket
from sav_mcp.errors import InvalidArgument, NotFound

ORDER_RE = re.compile(r"^\s*(?:ORD-?)?0*(\d{1,9})\s*$", re.IGNORECASE)
TICKET_RE = re.compile(r"^\s*(?:TCK-?)?0*(\d{1,9})\s*$", re.IGNORECASE)

# Arabic and common transliterations of the cities in the dataset.
CITY_ALIASES = {
    "تونس": "Tunis",
    "اريانة": "Ariana",
    "أريانة": "Ariana",
    "بن عروس": "Ben Arous",
    "منوبة": "La Manouba",
    "manouba": "La Manouba",
    "بنزرت": "Bizerte",
    "نابل": "Nabeul",
    "الحمامات": "Hammamet",
    "باجة": "Béja",
    "جندوبة": "Jendouba",
    "الكاف": "Le Kef",
    "kef": "Le Kef",
    "زغوان": "Zaghouan",
    "سليانة": "Siliana",
    "سوسة": "Sousse",
    "المنستير": "Monastir",
    "المهدية": "Mahdia",
    "القيروان": "Kairouan",
    "القصرين": "Kasserine",
    "سيدي بوزيد": "Sidi Bouzid",
    "صفاقس": "Sfax",
    "قابس": "Gabès",
    "مدنين": "Médenine",
    "جربة": "Djerba",
    "jerba": "Djerba",
    "قفصة": "Gafsa",
    "توزر": "Tozeur",
    "قبلي": "Kébili",
    "تطاوين": "Tataouine",
}


def fold(text: str) -> str:
    """Lowercase without accents, for matching user input."""
    decomposed = unicodedata.normalize("NFKD", text.strip().lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


async def resolve_city(session: AsyncSession, city: str) -> str:
    known = (await session.scalars(select(Customer.city).distinct())).all()
    wanted = CITY_ALIASES.get(city.strip(), city)
    wanted = CITY_ALIASES.get(fold(wanted), wanted)
    for name in known:
        if fold(name) == fold(wanted):
            return name
    raise InvalidArgument(
        f"Unknown city '{city}'.",
        hint="Use one of the cities listed in details.valid_cities.",
        valid_cities=sorted(known),
    )


def parse_order_ref(ref: str | int) -> int:
    match = ORDER_RE.match(str(ref))
    if not match:
        raise InvalidArgument(
            f"'{ref}' is not an order reference.",
            hint="Pass an order number like ORD-0012345 or its numeric id.",
        )
    return int(match.group(1))


def parse_ticket_ref(ref: str | int) -> int:
    match = TICKET_RE.match(str(ref))
    if not match:
        raise InvalidArgument(
            f"'{ref}' is not a ticket reference.",
            hint="Pass a ticket number like TCK-000123 or its numeric id.",
        )
    return int(match.group(1))


async def find_ticket(session: AsyncSession, ref: str | int) -> SupportTicket:
    ticket = await session.get(SupportTicket, parse_ticket_ref(ref))
    if ticket is None:
        raise NotFound(f"No ticket {ref}.", hint="Use list_tickets to find the ticket number.")
    return ticket


async def find_product(session: AsyncSession, ref: str, limit: int = 5) -> list[Product]:
    """By SKU or id first, then by name (every word must appear)."""
    ref = ref.strip()
    exact = await session.scalar(select(Product).where(Product.sku.ilike(ref)))
    if exact is not None:
        return [exact]
    if ref.isdigit():
        by_id = await session.get(Product, int(ref))
        if by_id is not None:
            return [by_id]
    words = [w for w in ref.split() if len(w) > 1]
    if not words:
        raise InvalidArgument("Give a SKU, a product id or words from the product name.")
    query = select(Product).where(*(Product.name.ilike(f"%{w}%") for w in words))
    products = (await session.scalars(query.order_by(Product.id).limit(limit))).all()
    if not products:
        raise NotFound(
            f"No product matches '{ref}'.",
            hint="Try fewer words, or the SKU (e.g. ELE-0123).",
        )
    return list(products)


def lateness(
    status: str, promised: date, delivered_at: datetime | None, today: date | None = None
) -> tuple[bool, int]:
    """(is_late, days_late). Delivered: compared with the delivery day. In progress: with today."""
    if delivered_at is not None:
        days = (delivered_at.date() - promised).days
    elif status in (OrderStatus.PENDING, OrderStatus.SHIPPED):
        days = ((today or clock.today()) - promised).days
    else:
        return False, 0
    return days > 0, max(days, 0)


def late_condition(today: date) -> ColumnElement[bool]:
    """SQL version of `lateness`."""
    return or_(
        and_(
            Order.delivered_at.is_not(None),
            cast(Order.delivered_at, Date) > Order.promised_delivery_date,
        ),
        and_(
            Order.delivered_at.is_(None),
            Order.status.in_([OrderStatus.PENDING, OrderStatus.SHIPPED]),
            Order.promised_delivery_date < today,
        ),
    )
