import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, cast
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import SessionLocal
from app.modules.dispatch.models import Assignment, AssignmentStatus
from app.modules.orders.models import Order
from app.modules.restaurants.models import Restaurant
from app.modules.riders import locations
from app.modules.riders.models import Rider
from app.modules.tracking import stream
from app.modules.tracking.eta import Eta, estimate

# decode_responses=True: stream entries are (id, {field: value}) with str everywhere.
Entries = list[tuple[str, dict[str, str]]]

HEARTBEAT_SECONDS = 15
READ_BLOCK_MS = 4000  # below the Redis client's socket timeout
MAX_STREAM_SECONDS = 3600  # clients reconnect with Last-Event-ID after this


async def current_rider(session: AsyncSession, order_id: UUID) -> Rider | None:
    """The active rider, or the one who completed the delivery."""
    rider_id = await session.scalar(
        select(Assignment.rider_id)
        .where(
            Assignment.order_id == order_id,
            Assignment.status.in_([AssignmentStatus.ACTIVE, AssignmentStatus.COMPLETED]),
        )
        .order_by(Assignment.assigned_at.desc())
        .limit(1)
    )
    return await session.get(Rider, rider_id) if rider_id else None


async def build_snapshot(session: AsyncSession, redis: Redis, order: Order) -> dict[str, Any]:
    restaurant = await session.get(Restaurant, order.restaurant_id)
    assert restaurant is not None
    rider = await current_rider(session, order.id)
    location = await locations.get_location(redis, rider.id) if rider else None
    eta = estimate(
        status=order.status,
        rider=(location.lat, location.lng) if location else None,
        rider_fresh=bool(location and location.fresh),
        restaurant=(restaurant.latitude, restaurant.longitude),
        drop=(order.delivery_lat, order.delivery_lng),
    )
    if rider and location is None and order.status not in stream.TERMINAL:
        eta = Eta(None, eta.method, None, True, "rider_location_unavailable")
    return {
        "order_id": str(order.id),
        "status": order.status,
        "dispatch_status": order.dispatch_status,
        "payment_status": order.payment_status,
        "rider": None
        if rider is None
        else {
            "id": str(rider.id),
            "name": rider.name,
            "location": None
            if location is None
            else {
                "lat": location.lat,
                "lng": location.lng,
                "observed_at": stream.iso(location.observed_at),
                "age_seconds": round(location.age_seconds, 1),
                "fresh": location.fresh,
            },
        },
        "eta": eta.as_dict(),
        "restaurant": {"lat": restaurant.latitude, "lng": restaurant.longitude},
        "delivery": {"lat": order.delivery_lat, "lng": order.delivery_lng},
        "updated_at": order.updated_at.isoformat(),
    }


async def refresh_order(
    session: AsyncSession, redis: Redis, order_id: UUID, status: str | None = None
) -> None:
    """After a committed change: update the ping-path cache and publish status + ETA.

    `status` is the transition's target, so each status event names the change it reports
    even if the order has already moved on by the time the outbox publishes it.
    """
    order = await session.get(Order, order_id, populate_existing=True)
    if order is None:
        return
    snapshot = await build_snapshot(session, redis, order)
    rider = snapshot["rider"]
    await stream.cache_track(
        redis,
        order.id,
        status=order.status,
        restaurant=(snapshot["restaurant"]["lat"], snapshot["restaurant"]["lng"]),
        drop=(order.delivery_lat, order.delivery_lng),
        rider_id=UUID(rider["id"]) if rider else None,
    )
    await stream.publish(
        redis,
        order.id,
        "status",
        {
            "status": status or order.status,
            "dispatch_status": order.dispatch_status,
            "rider_id": rider["id"] if rider else None,
        },
    )
    await stream.publish(redis, order.id, "eta", snapshot["eta"])


def sse(event: str, data: dict[str, Any], event_id: str | None = None) -> str:
    head = f"id: {event_id}\n" if event_id else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


async def _retained(redis: Redis, order_id: UUID, last_event_id: str) -> bool:
    """True if Last-Event-ID is still inside the capped stream, so replay is lossless."""
    oldest = cast(Entries, await redis.xrange(stream.stream_key(order_id), count=1))
    if not oldest:
        return False
    try:
        first_ms, first_seq = map(int, oldest[0][0].split("-"))
        ms, seq = map(int, last_event_id.split("-"))
    except ValueError:
        return False
    return (ms, seq) >= (first_ms, first_seq)


async def event_stream(
    redis: Redis,
    order_id: UUID,
    last_event_id: str | None,
    is_disconnected: Callable[[], Awaitable[bool]],
    max_seconds: float = MAX_STREAM_SECONDS,
) -> AsyncIterator[str]:
    """Yield SSE frames: snapshot (or replay after reconnect), then live events, heartbeats."""
    key = stream.stream_key(order_id)
    yield "retry: 3000\n\n"
    if last_event_id and await _retained(redis, order_id, last_event_id):
        cursor = last_event_id  # replay exactly what was missed, then continue live
    else:
        latest = cast(Entries, await redis.xrevrange(key, count=1))
        cursor = latest[0][0] if latest else "0-0"
        # Snapshot after reading the cursor: anything newer arrives as a live event.
        async with SessionLocal() as session:
            order = await session.get(Order, order_id)
            assert order is not None
            snapshot = await build_snapshot(session, redis, order)
        yield sse("snapshot", snapshot, cursor)
        if snapshot["status"] in stream.TERMINAL:
            return

    started = last_write = time.monotonic()
    while time.monotonic() - started < max_seconds:
        if await is_disconnected():
            return
        batches = cast(
            list[tuple[str, Entries]],
            await redis.xread({key: cursor}, block=READ_BLOCK_MS, count=100),
        )
        for _, entries in batches or []:
            for entry_id, fields in entries:
                cursor = entry_id
                data = json.loads(fields["data"])
                yield sse(fields["event"], data, entry_id)
                last_write = time.monotonic()
                if fields["event"] == "status" and data.get("status") in stream.TERMINAL:
                    return
        if time.monotonic() - last_write >= HEARTBEAT_SECONDS:
            yield ": heartbeat\n\n"
            last_write = time.monotonic()
        await asyncio.sleep(0)
