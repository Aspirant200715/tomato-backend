"""The single source of truth for which order status changes are legal, and for whom.

Pure functions only: guards that need data (payment, ownership, assignment) live in the
service, which calls `check_transition` while holding the order row lock.
"""

from enum import StrEnum

from app.core.exceptions import Conflict, Forbidden
from app.core.security import Role


class OrderStatus(StrEnum):
    PLACED = "PLACED"
    ACCEPTED = "ACCEPTED"
    READY = "READY"
    PICKED_UP = "PICKED_UP"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"


class PaymentStatus(StrEnum):
    PENDING = "PENDING"
    PAID = "PAID"
    FAILED = "FAILED"
    REFUND_REQUIRED = "REFUND_REQUIRED"


class DispatchStatus(StrEnum):
    NOT_STARTED = "NOT_STARTED"
    SEARCHING = "SEARCHING"
    OFFERED = "OFFERED"
    ASSIGNED = "ASSIGNED"
    NO_RIDER = "NO_RIDER"
    CLOSED = "CLOSED"


S, R = OrderStatus, Role

TRANSITIONS: dict[tuple[OrderStatus, OrderStatus], frozenset[Role]] = {
    (S.PLACED, S.ACCEPTED): frozenset({R.RESTAURANT, R.ADMIN}),
    (S.PLACED, S.CANCELLED): frozenset({R.CUSTOMER, R.RESTAURANT, R.ADMIN}),
    (S.ACCEPTED, S.READY): frozenset({R.RESTAURANT, R.ADMIN}),
    (S.ACCEPTED, S.CANCELLED): frozenset({R.RESTAURANT, R.ADMIN}),
    (S.READY, S.PICKED_UP): frozenset({R.RIDER, R.ADMIN}),
    (S.READY, S.CANCELLED): frozenset({R.ADMIN}),
    (S.PICKED_UP, S.DELIVERED): frozenset({R.RIDER, R.ADMIN}),
    (S.PICKED_UP, S.CANCELLED): frozenset({R.ADMIN}),
}

TERMINAL = frozenset({S.DELIVERED, S.CANCELLED})


def check_transition(current: OrderStatus, target: OrderStatus, role: Role) -> None:
    """Raise unless `role` may move an order from `current` to `target`."""
    allowed_roles = TRANSITIONS.get((current, target))
    if allowed_roles is None:
        raise Conflict(
            f"Cannot change order status from {current} to {target}.",
            code="INVALID_TRANSITION",
            details={
                "from": current,
                "to": target,
                "allowed": sorted(t for (f, t) in TRANSITIONS if f == current),
            },
        )
    if role not in allowed_roles:
        raise Forbidden(
            f"Role {role} cannot change order status from {current} to {target}.",
            code="TRANSITION_FORBIDDEN",
            details={"from": current, "to": target},
        )
