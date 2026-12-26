from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base, CreatedAt, UUIDPrimaryKey


class OfferStatus(StrEnum):
    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    DECLINED = "DECLINED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


class AssignmentStatus(StrEnum):
    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


class RiderOffer(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "rider_offers"
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING', 'ACCEPTED', 'DECLINED', 'EXPIRED', 'CANCELLED')", name="status"
        ),
        # Sequential offers, enforced by the database: one live offer per order at a time.
        Index(
            "uq_rider_offers_one_pending_per_order",
            "order_id",
            unique=True,
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index(
            "ix_rider_offers_pending_rider", "rider_id", postgresql_where=text("status = 'PENDING'")
        ),
        Index(
            "ix_rider_offers_pending_expiry",
            "expires_at",
            postgresql_where=text("status = 'PENDING'"),
        ),
        Index("ix_rider_offers_order_id", "order_id"),
    )

    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    rider_id: Mapped[UUID] = mapped_column(ForeignKey("riders.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(16), default=OfferStatus.PENDING)
    distance_m: Mapped[int]
    radius_km: Mapped[float]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Assignment(UUIDPrimaryKey, Base):
    __tablename__ = "assignments"
    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE', 'COMPLETED', 'CANCELLED')", name="status"),
        # The core invariant: an order is never actively assigned to two riders.
        Index(
            "uq_assignments_one_active_per_order",
            "order_id",
            unique=True,
            postgresql_where=text("status = 'ACTIVE'"),
        ),
        Index(
            "ix_assignments_active_rider", "rider_id", postgresql_where=text("status = 'ACTIVE'")
        ),
        Index("ix_assignments_order_id", "order_id"),
    )

    order_id: Mapped[UUID] = mapped_column(ForeignKey("orders.id", ondelete="CASCADE"))
    rider_id: Mapped[UUID] = mapped_column(ForeignKey("riders.id", ondelete="RESTRICT"))
    offer_id: Mapped[UUID] = mapped_column(
        ForeignKey("rider_offers.id", ondelete="RESTRICT"), unique=True
    )
    status: Mapped[str] = mapped_column(String(16), default=AssignmentStatus.ACTIVE)
    assigned_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
