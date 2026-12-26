"""Imports every ORM model so Base.metadata is complete (used by Alembic and tests)."""

from app.core.outbox import OutboxEvent
from app.database import Base
from app.modules.auth.models import User
from app.modules.dispatch.models import Assignment, RiderOffer
from app.modules.orders.models import IdempotencyRecord, Order, OrderEvent, OrderItem
from app.modules.payments.models import Payment, PaymentEvent
from app.modules.restaurants.models import Restaurant
from app.modules.riders.models import Rider

__all__ = [
    "Assignment",
    "Base",
    "IdempotencyRecord",
    "Order",
    "OrderEvent",
    "OrderItem",
    "OutboxEvent",
    "Payment",
    "PaymentEvent",
    "Restaurant",
    "Rider",
    "RiderOffer",
    "User",
]
