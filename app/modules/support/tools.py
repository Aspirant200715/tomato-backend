"""Support tools: read-only views of ONE already-authorised order, built from the same domain
services the API uses. The LLM can call them, but they are bound to the authorised order id,
so a prompt cannot make them read anyone else's data."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.dispatch.models import RiderOffer
from app.modules.orders.models import Order, OrderEvent
from app.modules.restaurants.models import Restaurant
from app.modules.tracking.service import build_snapshot

TOOL_NAMES = (
    "get_order",
    "get_order_status",
    "get_assigned_rider",
    "get_latest_rider_location",
    "get_dispatch_history",
    "get_eta",
)

_DESCRIPTIONS = {
    "get_order": "Order state, payment state, restaurant and timestamps.",
    "get_order_status": "Current order status and its recent status transitions.",
    "get_assigned_rider": "The assigned rider, or assigned=false if no rider is assigned yet.",
    "get_latest_rider_location": "The rider's latest location with its age and freshness.",
    "get_dispatch_history": "Offers made to riders, declines, expiries and no-rider outcomes.",
    "get_eta": "Current delivery time estimate, its method and limitations.",
}

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": name,
            "description": _DESCRIPTIONS[name],
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string", "description": "The order id."}},
                "required": ["order_id"],
            },
        },
    }
    for name in TOOL_NAMES
]


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


class OrderFacts:
    """All facts about one order, gathered once per question."""

    def __init__(
        self,
        order: Order,
        restaurant: Restaurant,
        snapshot: dict[str, Any],
        events: list[OrderEvent],
        offers: list[RiderOffer],
    ) -> None:
        self.order = order
        self.restaurant = restaurant
        self.snapshot = snapshot
        self.events = events
        self.offers = offers
        self.now = datetime.now(UTC)

    def event_time(self, event_type: str, to_status: str | None = None) -> datetime | None:
        for e in reversed(self.events):
            if e.event_type == event_type and (to_status is None or e.to_status == to_status):
                return e.created_at
        return None

    # ---- the six tools ----

    def get_order(self) -> dict[str, Any]:
        o = self.order
        return {
            "order_id": str(o.id),
            "status": o.status,
            "payment_status": o.payment_status,
            "dispatch_status": o.dispatch_status,
            "total_paise": o.total,
            "restaurant": {"id": str(self.restaurant.id), "name": self.restaurant.name},
            "created_at": _iso(o.created_at),
            "ready_at": _iso(o.ready_at),
            "updated_at": _iso(o.updated_at),
        }

    def get_order_status(self) -> dict[str, Any]:
        transitions = [
            {"from": e.from_status, "to": e.to_status, "at": _iso(e.created_at), "by": e.actor_role}
            for e in self.events
            if e.event_type in ("order.created", "order.status_changed")
        ]
        return {"status": self.order.status, "recent_transitions": transitions[-10:]}

    def get_assigned_rider(self) -> dict[str, Any]:
        rider = self.snapshot["rider"]
        if rider is None:
            return {"assigned": False, "dispatch_status": self.order.dispatch_status}
        return {"assigned": True, "rider_id": rider["id"], "name": rider["name"]}

    def get_latest_rider_location(self) -> dict[str, Any]:
        rider = self.snapshot["rider"]
        if rider is None:
            return {"available": False, "reason": "no_rider_assigned"}
        if rider["location"] is None:
            return {"available": False, "reason": "no_recent_location"}
        loc = rider["location"]
        return {"available": True, **loc, "stale": not loc["fresh"]}

    def get_dispatch_history(self) -> dict[str, Any]:
        offers = [
            {
                "rider_id": str(o.rider_id),
                "status": o.status,
                "offered_at": _iso(o.created_at),
                "expires_at": _iso(o.expires_at),
                "distance_m": o.distance_m,
            }
            for o in self.offers
        ]
        return {
            "dispatch_status": self.order.dispatch_status,
            "offers": offers,
            "declined": sum(o.status == "DECLINED" for o in self.offers),
            "expired": sum(o.status == "EXPIRED" for o in self.offers),
            "no_rider_events": sum(e.event_type == "dispatch.no_rider" for e in self.events),
        }

    def get_eta(self) -> dict[str, Any]:
        eta = dict(self.snapshot["eta"])
        eta["limitations"] = "Straight-line distance at an assumed city speed; not road routing."
        return eta

    def call(self, name: str) -> dict[str, Any]:
        if name not in TOOL_NAMES:
            return {"error": "unknown_tool"}
        result: dict[str, Any] = getattr(self, name)()
        return result


async def gather_facts(session: AsyncSession, redis: Redis, order: Order) -> OrderFacts:
    restaurant = await session.get(Restaurant, order.restaurant_id)
    assert restaurant is not None
    events = list(
        await session.scalars(
            select(OrderEvent).where(OrderEvent.order_id == order.id).order_by(OrderEvent.id)
        )
    )
    offers = list(
        await session.scalars(
            select(RiderOffer)
            .where(RiderOffer.order_id == order.id)
            .order_by(RiderOffer.created_at)
        )
    )
    snapshot = await build_snapshot(session, redis, order)
    return OrderFacts(order, restaurant, snapshot, events, offers)


def tool_call_allowed(args: dict[str, Any], order_id: UUID) -> bool:
    """Tool arguments come from the model: anything but the authorised order is refused."""
    return str(args.get("order_id", order_id)) == str(order_id)
