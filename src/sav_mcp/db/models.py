"""Operational (OLTP) schema. Column comments are served by the schema://database resource.

Money is NUMERIC(12, 3): the Tunisian dinar has 1000 millimes.
"""

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

Money = Numeric(12, 3)


class Base(DeclarativeBase):
    pass


def _one_of(column: str, values: type[StrEnum]) -> CheckConstraint:
    allowed = ", ".join(f"'{v.value}'" for v in values)
    return CheckConstraint(f"{column} IN ({allowed})", name=f"ck_%(table_name)s_{column}")


class OrderStatus(StrEnum):
    PENDING = "pending"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    RETURNED = "returned"
    CANCELLED = "cancelled"


class ShipmentStatus(StrEnum):
    PREPARING = "preparing"
    IN_TRANSIT = "in_transit"
    OUT_FOR_DELIVERY = "out_for_delivery"
    DELIVERED = "delivered"
    RETURNED_TO_SENDER = "returned_to_sender"


class ReturnStatus(StrEnum):
    REQUESTED = "requested"
    APPROVED = "approved"
    REJECTED = "rejected"
    RECEIVED = "received"
    REFUNDED = "refunded"


class TicketStatus(StrEnum):
    OPEN = "open"
    PENDING_CUSTOMER = "pending_customer"
    ESCALATED = "escalated"
    RESOLVED = "resolved"
    CLOSED = "closed"


class TicketPriority(StrEnum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


class RefundStatus(StrEnum):
    PENDING = "pending"
    COMPLETED = "completed"
    FAILED = "failed"


class ReservationStatus(StrEnum):
    ACTIVE = "active"
    RELEASED = "released"
    CONSUMED = "consumed"


class Customer(Base):
    __tablename__ = "customers"
    __table_args__ = {
        "comment": "People who buy from the shop. Contains PII (email, phone, address)."
    }

    id: Mapped[int] = mapped_column(primary_key=True)
    full_name: Mapped[str] = mapped_column(String(120), comment="First and last name")
    email: Mapped[str] = mapped_column(String(200), unique=True, comment="PII: email address")
    phone: Mapped[str] = mapped_column(String(20), comment="PII: phone number, +216 format")
    city: Mapped[str] = mapped_column(String(60), index=True, comment="Delivery city in Tunisia")
    governorate: Mapped[str] = mapped_column(String(60), comment="Tunisian governorate of the city")
    address: Mapped[str] = mapped_column(String(200), comment="PII: street address")
    segment: Mapped[str] = mapped_column(
        String(20), default="regular", comment="regular, vip or new (first 30 days)"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), comment="Account creation time (UTC)"
    )

    orders: Mapped[list["Order"]] = relationship(back_populates="customer")


class Warehouse(Base):
    __tablename__ = "warehouses"
    __table_args__ = {"comment": "Stock locations."}

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(10), unique=True, comment="Short code, e.g. TUN1")
    name: Mapped[str] = mapped_column(String(80))
    city: Mapped[str] = mapped_column(String(60))


class Product(Base):
    __tablename__ = "products"
    __table_args__ = {"comment": "Catalogue items."}

    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(String(30), unique=True, comment="Stock keeping unit")
    name: Mapped[str] = mapped_column(String(160))
    category: Mapped[str] = mapped_column(String(60), index=True, comment="Catalogue category")
    unit_price: Mapped[Decimal] = mapped_column(Money, comment="Current price in TND, VAT included")
    active: Mapped[bool] = mapped_column(Boolean, default=True, comment="False when discontinued")


class Inventory(Base):
    __tablename__ = "inventory"
    __table_args__ = (
        CheckConstraint("quantity_on_hand >= 0", name="ck_inventory_on_hand"),
        CheckConstraint(
            "quantity_reserved >= 0 AND quantity_reserved <= quantity_on_hand",
            name="ck_inventory_reserved",
        ),
        {"comment": "Stock per product and warehouse. Available = on_hand - reserved."},
    )

    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), primary_key=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"), primary_key=True)
    quantity_on_hand: Mapped[int] = mapped_column(Integer, comment="Units physically present")
    quantity_reserved: Mapped[int] = mapped_column(
        Integer, default=0, comment="Units held for orders or reservations"
    )
    reorder_point: Mapped[int] = mapped_column(
        Integer, comment="Below this many available units the item is low on stock"
    )

    product: Mapped[Product] = relationship()
    warehouse: Mapped[Warehouse] = relationship()


class StockReservation(Base):
    __tablename__ = "stock_reservations"
    __table_args__ = (
        _one_of("status", ReservationStatus),
        CheckConstraint("quantity > 0", name="ck_stock_reservations_quantity"),
        {"comment": "Temporary holds on stock created by reserve_stock."},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"))
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"))
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), comment="Optional order")
    quantity: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default=ReservationStatus.ACTIVE)
    reason: Mapped[str] = mapped_column(String(200))
    created_by: Mapped[str] = mapped_column(String(80), comment="Token subject that reserved")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        _one_of("status", OrderStatus),
        Index("ix_orders_status_created", "status", "created_at"),
        {"comment": "Customer orders. Totals are in TND and include shipping."},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_number: Mapped[str] = mapped_column(String(20), unique=True, comment="e.g. ORD-0012345")
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    status: Mapped[str] = mapped_column(
        String(20), comment="pending, shipped, delivered, returned or cancelled"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), index=True, comment="Order time (UTC)"
    )
    shipping_city: Mapped[str] = mapped_column(String(60), index=True)
    payment_method: Mapped[str] = mapped_column(String(20), comment="cash_on_delivery or card")
    subtotal: Mapped[Decimal] = mapped_column(Money, comment="Sum of line totals, TND")
    shipping_fee: Mapped[Decimal] = mapped_column(Money, comment="TND")
    total: Mapped[Decimal] = mapped_column(Money, comment="subtotal + shipping_fee, TND")
    promised_delivery_date: Mapped[date] = mapped_column(
        Date, comment="Delivery date promised at checkout; later delivery is late"
    )
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    customer: Mapped[Customer] = relationship(back_populates="orders")
    items: Mapped[list["OrderItem"]] = relationship(back_populates="order", order_by="OrderItem.id")
    shipments: Mapped[list["Shipment"]] = relationship(back_populates="order")
    returns: Mapped[list["Return"]] = relationship(back_populates="order")
    refunds: Mapped[list["Refund"]] = relationship(back_populates="order")


class OrderItem(Base):
    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_order_items_quantity"),
        {"comment": "Order lines. unit_price is the price paid, not the current price."},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id"), index=True)
    quantity: Mapped[int] = mapped_column(Integer)
    unit_price: Mapped[Decimal] = mapped_column(Money, comment="TND paid per unit")
    line_total: Mapped[Decimal] = mapped_column(Money, comment="quantity * unit_price, TND")

    order: Mapped[Order] = relationship(back_populates="items")
    product: Mapped[Product] = relationship()


class Shipment(Base):
    __tablename__ = "shipments"
    __table_args__ = (
        _one_of("status", ShipmentStatus),
        {"comment": "Parcels sent to customers."},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id"))
    carrier: Mapped[str] = mapped_column(String(40))
    tracking_number: Mapped[str] = mapped_column(String(40), unique=True)
    status: Mapped[str] = mapped_column(String(30))
    shipped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    estimated_delivery: Mapped[date] = mapped_column(Date)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_event: Mapped[str] = mapped_column(String(200), comment="Latest carrier scan")

    order: Mapped[Order] = relationship(back_populates="shipments")
    warehouse: Mapped[Warehouse] = relationship()


class Return(Base):
    __tablename__ = "returns"
    __table_args__ = (
        _one_of("status", ReturnStatus),
        CheckConstraint("quantity > 0", name="ck_returns_quantity"),
        {"comment": "Return requests (RMA)."},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    rma_number: Mapped[str] = mapped_column(String(20), unique=True, comment="e.g. RMA-000123")
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    order_item_id: Mapped[int] = mapped_column(ForeignKey("order_items.id"))
    quantity: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(40), comment="Reason code, see policy://returns")
    comment: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20))
    created_by: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    order: Mapped[Order] = relationship(back_populates="returns")
    item: Mapped[OrderItem] = relationship()


class SupportTicket(Base):
    __tablename__ = "support_tickets"
    __table_args__ = (
        _one_of("status", TicketStatus),
        _one_of("priority", TicketPriority),
        {"comment": "After-sales (SAV) tickets."},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_number: Mapped[str] = mapped_column(String(20), unique=True, comment="e.g. TCK-000123")
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), index=True)
    subject: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(
        String(30), comment="late_delivery, damaged, wrong_item, refund, return, other"
    )
    channel: Mapped[str] = mapped_column(String(20), comment="email, phone, chat or facebook")
    priority: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    customer: Mapped[Customer] = relationship()
    notes: Mapped[list["TicketNote"]] = relationship(
        back_populates="ticket", order_by="TicketNote.id"
    )


class TicketNote(Base):
    __tablename__ = "ticket_notes"
    __table_args__ = {
        "comment": "Messages on a ticket. Bodies written by customers are untrusted input."
    }

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("support_tickets.id"), index=True)
    author_type: Mapped[str] = mapped_column(String(20), comment="customer, agent or system")
    author: Mapped[str] = mapped_column(String(80))
    body: Mapped[str] = mapped_column(Text)
    internal: Mapped[bool] = mapped_column(Boolean, default=False, comment="Hidden from customer")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    ticket: Mapped[SupportTicket] = relationship(back_populates="notes")


class Refund(Base):
    __tablename__ = "refunds"
    __table_args__ = (
        _one_of("status", RefundStatus),
        CheckConstraint("amount > 0", name="ck_refunds_amount"),
        {"comment": "Money given back to customers, TND."},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    return_id: Mapped[int | None] = mapped_column(ForeignKey("returns.id"))
    amount: Mapped[Decimal] = mapped_column(Money)
    reason: Mapped[str] = mapped_column(String(200))
    method: Mapped[str] = mapped_column(String(20), comment="original_payment, voucher or transfer")
    status: Mapped[str] = mapped_column(String(20))
    created_by: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    order: Mapped[Order] = relationship(back_populates="refunds")


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = {"comment": "One row per write-tool call, including dry runs and refusals."}

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor: Mapped[str] = mapped_column(String(80), comment="Token subject")
    role: Mapped[str] = mapped_column(String(20))
    tool: Mapped[str] = mapped_column(String(60), index=True)
    arguments: Mapped[dict[str, Any]] = mapped_column(JSON)
    dry_run: Mapped[bool] = mapped_column(Boolean)
    outcome: Mapped[str] = mapped_column(
        String(20), comment="applied, previewed, refused, replayed or error"
    )
    detail: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str | None] = mapped_column(String(100))


class AppMeta(Base):
    __tablename__ = "app_meta"
    __table_args__ = {"comment": "Facts about the dataset, e.g. the seed anchor date."}

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint("actor", "tool", "key", name="uq_idempotency_actor_tool_key"),
        {"comment": "Results of applied writes, replayed when the same key is sent again."},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    actor: Mapped[str] = mapped_column(String(80))
    tool: Mapped[str] = mapped_column(String(60))
    key: Mapped[str] = mapped_column(String(100))
    request_hash: Mapped[str] = mapped_column(String(64), comment="sha256 of the arguments")
    response: Mapped[dict[str, Any]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
