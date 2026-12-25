"""Sales aggregates over the operational database."""

from datetime import date
from decimal import Decimal
from typing import Literal

from sqlalchemy import Date, Label, String, cast, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from sav_mcp import clock
from sav_mcp.db.models import Order, OrderItem, OrderStatus, Product, Refund
from sav_mcp.errors import InvalidArgument
from sav_mcp.schemas import SalesRow, SalesSummary

MAX_DAYS = 731
MAX_ROWS = 400


async def sales_summary(
    session: AsyncSession,
    date_from: date,
    date_to: date,
    granularity: Literal["day", "week", "month"] = "month",
    dimension: Literal["none", "city", "category"] = "none",
) -> SalesSummary:
    if date_from > date_to:
        raise InvalidArgument("date_from is after date_to.", hint="Swap the two dates.")
    if (date_to - date_from).days > MAX_DAYS:
        raise InvalidArgument(
            f"The period is longer than {MAX_DAYS} days.", hint="Split it into smaller periods."
        )
    start, end = clock.day_start(date_from), clock.day_end(date_to)
    period = cast(func.date_trunc(granularity, Order.created_at), Date).label("period")
    group: Label[str] = {
        "none": literal(None, String).label("grp"),
        "city": Order.shipping_city.label("grp"),
        "category": Product.category.label("grp"),
    }[dimension]
    query = (
        select(
            period,
            group,
            func.count(func.distinct(Order.id)).label("orders"),
            func.sum(OrderItem.quantity).label("units"),
            func.sum(OrderItem.line_total).label("revenue"),
        )
        .join(OrderItem, OrderItem.order_id == Order.id)
        .join(Product, Product.id == OrderItem.product_id)
        .where(
            Order.created_at >= start,
            Order.created_at < end,
            Order.status != OrderStatus.CANCELLED,
        )
        .group_by(period, group)
        .order_by(period, func.sum(OrderItem.line_total).desc())
    )
    rows = (await session.execute(query.limit(MAX_ROWS + 1))).all()
    truncated = len(rows) > MAX_ROWS
    rows = rows[:MAX_ROWS]

    totals = (
        await session.execute(
            select(
                func.count(func.distinct(Order.id)),
                func.coalesce(func.sum(OrderItem.line_total), 0),
            )
            .join(OrderItem, OrderItem.order_id == Order.id)
            .where(
                Order.created_at >= start,
                Order.created_at < end,
                Order.status != OrderStatus.CANCELLED,
            )
        )
    ).one()
    refunds = await session.scalar(
        select(func.coalesce(func.sum(Refund.amount), 0)).where(
            Refund.created_at >= start, Refund.created_at < end, Refund.status != "failed"
        )
    )
    return SalesSummary(
        date_from=date_from,
        date_to=date_to,
        granularity=granularity,
        dimension=dimension,
        rows=[
            SalesRow(
                period=r.period, group=r.grp, orders=r.orders, units=r.units, revenue=r.revenue
            )
            for r in rows
        ],
        total_orders=totals[0],
        total_revenue=totals[1],
        refunds=refunds or Decimal(0),
        truncated=truncated,
    )
