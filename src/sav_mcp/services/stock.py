"""Stock reads: levels per warehouse and the low-stock report."""

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from sav_mcp import clock
from sav_mcp.db.models import Inventory, Order, OrderItem, OrderStatus, Product, Warehouse
from sav_mcp.errors import InvalidArgument
from sav_mcp.schemas import LowStockItem, LowStockReport, ProductStock, StockCheck, StockLevel
from sav_mcp.services.common import find_product, fold


async def resolve_warehouse(session: AsyncSession, ref: str) -> Warehouse:
    """By code (TUN1) or city (Sfax)."""
    warehouses = (await session.scalars(select(Warehouse))).all()
    for w in warehouses:
        if fold(ref) in (fold(w.code), fold(w.city)):
            return w
    raise InvalidArgument(
        f"Unknown warehouse '{ref}'.",
        hint="Use a warehouse code or city from details.warehouses.",
        warehouses=[f"{w.code} ({w.city})" for w in warehouses],
    )


def level(inv: Inventory) -> StockLevel:
    available = inv.quantity_on_hand - inv.quantity_reserved
    return StockLevel(
        warehouse=inv.warehouse.code,
        warehouse_city=inv.warehouse.city,
        on_hand=inv.quantity_on_hand,
        reserved=inv.quantity_reserved,
        available=available,
        reorder_point=inv.reorder_point,
        low_stock=available < inv.reorder_point,
    )


async def check_stock(
    session: AsyncSession, product: str, warehouse: str | None = None
) -> StockCheck:
    products = await find_product(session, product)
    wh = await resolve_warehouse(session, warehouse) if warehouse else None
    out = []
    for p in products:
        query = (
            select(Inventory)
            .where(Inventory.product_id == p.id)
            .options(selectinload(Inventory.warehouse))
            .order_by(Inventory.warehouse_id)
        )
        if wh is not None:
            query = query.where(Inventory.warehouse_id == wh.id)
        levels = [level(i) for i in (await session.scalars(query)).all()]
        out.append(
            ProductStock(
                product_id=p.id,
                sku=p.sku,
                name=p.name,
                category=p.category,
                unit_price=p.unit_price,
                active=p.active,
                total_available=sum(lv.available for lv in levels),
                levels=levels,
            )
        )
    note = None
    if len(products) > 1:
        note = f"{len(products)} products match; pass the SKU to check one."
    return StockCheck(products=out, note=note)


async def low_stock_report(
    session: AsyncSession,
    warehouse: str | None = None,
    category: str | None = None,
    limit: int = 25,
) -> LowStockReport:
    today = clock.today()
    available = Inventory.quantity_on_hand - Inventory.quantity_reserved
    sold = (
        select(OrderItem.product_id, func.sum(OrderItem.quantity).label("units"))
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            Order.created_at >= clock.day_start(today - timedelta(days=30)),
            Order.created_at < clock.day_end(today),
            Order.status != OrderStatus.CANCELLED,
        )
        .group_by(OrderItem.product_id)
        .subquery()
    )
    filters = [Product.active.is_(True), available < Inventory.reorder_point]
    if warehouse:
        filters.append(Inventory.warehouse_id == (await resolve_warehouse(session, warehouse)).id)
    if category:
        categories = (await session.scalars(select(Product.category).distinct())).all()
        match = next((c for c in categories if fold(c) == fold(category)), None)
        if match is None:
            raise InvalidArgument(
                f"Unknown category '{category}'.",
                hint="Use a category from details.categories.",
                categories=sorted(categories),
            )
        filters.append(Product.category == match)
    base = (
        select(
            Product.sku,
            Product.name,
            Product.category,
            Warehouse.code,
            available.label("available"),
            Inventory.reorder_point,
            func.coalesce(sold.c.units, 0).label("sold"),
        )
        .join(Product, Product.id == Inventory.product_id)
        .join(Warehouse, Warehouse.id == Inventory.warehouse_id)
        .outerjoin(sold, sold.c.product_id == Inventory.product_id)
        .where(*filters)
    )
    total = await session.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = (
        await session.execute(
            base.order_by((Inventory.reorder_point - available).desc(), Product.sku).limit(limit)
        )
    ).all()
    return LowStockReport(
        items=[
            LowStockItem(
                sku=r.sku,
                name=r.name,
                category=r.category,
                warehouse=r.code,
                available=r.available,
                reorder_point=r.reorder_point,
                shortfall=r.reorder_point - r.available,
                sold_last_30_days=r.sold,
            )
            for r in rows
        ],
        total=total,
        as_of=today,
    )
