"""Deterministic delay classification from evidence. The LLM never decides this."""

from dataclasses import asdict, dataclass, field
from datetime import timedelta
from enum import StrEnum
from typing import Any

from app.modules.support.tools import OrderFacts

PAID_NOT_ACCEPTED = timedelta(minutes=10)
PREPARATION = timedelta(minutes=25)
SEARCHING_TOO_LONG = timedelta(minutes=3)
OFFER_TIMEOUTS_THRESHOLD = 2
DELIVERY_LEG = timedelta(minutes=40)


class DelayReason(StrEnum):
    PREPARATION_DELAY = "PREPARATION_DELAY"
    NO_RIDER_AVAILABLE = "NO_RIDER_AVAILABLE"
    OFFER_TIMEOUTS = "OFFER_TIMEOUTS"
    STALE_RIDER_LOCATION = "STALE_RIDER_LOCATION"
    ROUTE_DELAY = "ROUTE_DELAY"
    ON_TIME = "ON_TIME"


# Most actionable first: if several apply, `primary` is the earliest in this list.
PRIORITY = [
    DelayReason.NO_RIDER_AVAILABLE,
    DelayReason.OFFER_TIMEOUTS,
    DelayReason.PREPARATION_DELAY,
    DelayReason.STALE_RIDER_LOCATION,
    DelayReason.ROUTE_DELAY,
]


@dataclass
class Classification:
    primary: DelayReason
    reasons: list[DelayReason] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def classify(facts: OrderFacts) -> Classification:
    order, now = facts.order, facts.now
    found: dict[DelayReason, Any] = {}

    if order.status in ("DELIVERED", "CANCELLED"):
        return Classification(DelayReason.ON_TIME, [], {"status": order.status})

    paid_at = facts.event_time("payment.succeeded")
    accepted_at = facts.event_time("order.status_changed", "ACCEPTED")
    if order.status == "PLACED" and paid_at and now - paid_at > PAID_NOT_ACCEPTED:
        found[DelayReason.PREPARATION_DELAY] = {
            "waiting_for": "restaurant_acceptance",
            "minutes_since_payment": round((now - paid_at).total_seconds() / 60, 1),
        }
    if order.status == "ACCEPTED" and accepted_at and now - accepted_at > PREPARATION:
        found[DelayReason.PREPARATION_DELAY] = {
            "waiting_for": "food_preparation",
            "minutes_since_accepted": round((now - accepted_at).total_seconds() / 60, 1),
        }

    if order.status == "READY" and order.dispatch_status != "ASSIGNED":
        no_rider = order.dispatch_status == "NO_RIDER"
        searching_long = order.ready_at is not None and now - order.ready_at > SEARCHING_TOO_LONG
        if no_rider or searching_long:
            found[DelayReason.NO_RIDER_AVAILABLE] = {
                "dispatch_status": order.dispatch_status,
                "minutes_since_ready": round((now - order.ready_at).total_seconds() / 60, 1)
                if order.ready_at
                else None,
            }

    timeouts = [o for o in facts.offers if o.status in ("EXPIRED", "DECLINED")]
    if len(timeouts) >= OFFER_TIMEOUTS_THRESHOLD and order.status == "READY":
        found[DelayReason.OFFER_TIMEOUTS] = {
            "expired": sum(o.status == "EXPIRED" for o in timeouts),
            "declined": sum(o.status == "DECLINED" for o in timeouts),
        }

    rider = facts.snapshot["rider"]
    if rider is not None and order.status in ("READY", "PICKED_UP"):
        location = rider["location"]
        if location is None or not location["fresh"]:
            found[DelayReason.STALE_RIDER_LOCATION] = {
                "age_seconds": location["age_seconds"] if location else None
            }

    picked_at = facts.event_time("order.status_changed", "PICKED_UP")
    if order.status == "PICKED_UP" and picked_at and now - picked_at > DELIVERY_LEG:
        found[DelayReason.ROUTE_DELAY] = {
            "minutes_since_pickup": round((now - picked_at).total_seconds() / 60, 1)
        }

    reasons = [r for r in PRIORITY if r in found]
    if not reasons:
        return Classification(DelayReason.ON_TIME, [], {"status": order.status})
    return Classification(reasons[0], reasons, {r.value: found[r] for r in reasons})
