from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base, CreatedAt, UUIDPrimaryKey
from app.modules.orders.state_machine import DispatchStatus, OrderStatus, PaymentStatus


def _in(column: str, values: type[Any]) -> str:
    return f"{column} IN ({', '.join(repr(v.value) for v in values)})"


class Order(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(_in("status", OrderStatus), name="status"),
        CheckConstraint(_in("payment_status", PaymentStatus), name="payment_status"),
        CheckConstraint(_in("dispatch_status", DispatchStatus), name="dispatch_status"),
        CheckConstraint("total >= 0", name="total_non_negative"),
        CheckConstraint("delivery_lat BETWEEN -90 AND 90", name="delivery_lat"),
        CheckConstraint("delivery_lng BETWEEN -180 AND 180", name="delivery_lng"),
        Index("ix_orders_status_dispatch_status", "status", "dispatch_status"),
    )

    customer_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), index=True
    )
    restaurant_id: Mapped[UUID] = mapped_column(
        ForeignKey("restaurants.id", ondelete="RESTRICT"), index=True
    )
    status: Mapped[str] = mapped_column(String(16), default=OrderStatus.PLACED)
    payment_status: Mapped[str] = mapped_column(String(16), default=PaymentStatus.PENDING)
    dispatch_status: Mapped[str] = mapped_column(String(16), default=DispatchStatus.NOT_STARTED)
    total: Mapped[int] = mapped_column(BigInteger)
    delivery_lat: Mapped[float]
    delivery_lng: Mapped[float]
    dispatch_attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    version: Mapped[int] = mapped_column(default=1, server_default="1")
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    items: Mapped[list["OrderItem"]] = relationship(
        back_populates="order", lazy="selectin", order_by="OrderItem.position"
    )


class OrderItem(UUIDPrimaryKey, Base):
    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("unit_price >= 0", name="unit_price_non_negative"),
    )

    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)
    position: Mapped[int]
    item_name: Mapped[str] = mapped_column(String(200))
    quantity: Mapped[int]
    unit_price: Mapped[int] = mapped_column(BigInteger)

    order: Mapped[Order] = relationship(back_populates="items")


class IdempotencyRecord(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (
        # Concurrent requests with the same key race on this constraint; exactly one wins.
        UniqueConstraint("customer_id", "idempotency_key", name="uq_idempotency_customer_key"),
    )

    customer_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    idempotency_key: Mapped[str] = mapped_column(String(255))
    request_hash: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"), index=True)


class OrderEvent(CreatedAt, Base):
    """Append-only audit trail of every state change."""

    __tablename__ = "order_events"
    __table_args__ = (Index("ix_order_events_order_id_id", "order_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    event_type: Mapped[str] = mapped_column(String(64))
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str | None] = mapped_column(String(16))
    actor_id: Mapped[UUID | None]
    actor_role: Mapped[str | None] = mapped_column(String(16))
    details: Mapped[dict[str, Any]] = mapped_column("metadata", JSONB, default=dict)
