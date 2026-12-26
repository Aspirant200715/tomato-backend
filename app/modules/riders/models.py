from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base, CreatedAt, UUIDPrimaryKey


class RiderStatus(StrEnum):
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"


class Rider(UUIDPrimaryKey, CreatedAt, Base):
    __tablename__ = "riders"
    __table_args__ = (
        CheckConstraint("capacity > 0", name="capacity_positive"),
        # The invariant that matters most: load can never exceed capacity, even under races.
        CheckConstraint(
            "active_load >= 0 AND active_load <= capacity", name="load_within_capacity"
        ),
        CheckConstraint("status IN ('ONLINE', 'OFFLINE')", name="status"),
    )

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    capacity: Mapped[int]
    active_load: Mapped[int] = mapped_column(default=0, server_default="0")
    status: Mapped[str] = mapped_column(
        String(16), default=RiderStatus.OFFLINE, server_default=RiderStatus.OFFLINE
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
