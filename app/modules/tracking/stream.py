"""Per-order tracking events in a capped Redis Stream (gives SSE ids and Last-Event-ID replay).

Keys:
  order:{id}:events  stream of {event, data}; capped, expires after inactivity
  order:{id}:track   hash cached for the ping path: status, coordinates, rider, last ETA
  rider:{id}:orders  set of orders this rider is actively delivering
Status events are published by the outbox (only after commit); location and ETA events are
published from the ping path for the assigned rider only.
"""

import json
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from redis.asyncio import Redis

from app.modules.tracking.eta import estimate

STREAM_MAXLEN = 500
KEY_TTL_SECONDS = 6 * 3600
TERMINAL = {"DELIVERED", "CANCELLED"}


def stream_key(order_id: UUID | str) -> str:
    return f"order:{order_id}:events"


def track_key(order_id: UUID | str) -> str:
    return f"order:{order_id}:track"


def rider_orders_key(rider_id: UUID | str) -> str:
    return f"rider:{rider_id}:orders"


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat()


async def publish(redis: Redis, order_id: UUID | str, event: str, data: dict[str, Any]) -> str:
    key = stream_key(order_id)
    async with redis.pipeline(transaction=False) as pipe:
        pipe.xadd(
            key,
            {"event": event, "data": json.dumps(data, default=str)},
            maxlen=STREAM_MAXLEN,
            approximate=True,
        )
        pipe.expire(key, KEY_TTL_SECONDS)
        event_id, _ = await pipe.execute()
    return str(event_id)


async def cache_track(
    redis: Redis,
    order_id: UUID,
    *,
    status: str,
    restaurant: tuple[float, float],
    drop: tuple[float, float],
    rider_id: UUID | None,
) -> None:
    key = track_key(order_id)
    async with redis.pipeline(transaction=False) as pipe:
        pipe.hset(
            key,
            mapping={
                "status": status,
                "rlat": restaurant[0],
                "rlng": restaurant[1],
                "dlat": drop[0],
                "dlng": drop[1],
                "rider_id": str(rider_id) if rider_id else "",
            },
        )
        pipe.expire(key, KEY_TTL_SECONDS)
        if rider_id and status not in TERMINAL:
            pipe.sadd(rider_orders_key(rider_id), str(order_id))
            pipe.expire(rider_orders_key(rider_id), KEY_TTL_SECONDS)
        elif rider_id:
            pipe.srem(rider_orders_key(rider_id), str(order_id))
        await pipe.execute()


async def on_rider_ping(
    redis: Redis, rider_id: UUID, lat: float, lng: float, observed_at: float
) -> int:
    """Fan a ping out to the streams of orders this rider is delivering. Returns the count."""
    order_ids = cast(set[str], await redis.smembers(rider_orders_key(rider_id)))
    published = 0
    for order_id in order_ids:
        track = cast(dict[str, str], await redis.hgetall(track_key(order_id)))
        if not track or track.get("status") in TERMINAL or track.get("rider_id") != str(rider_id):
            await redis.srem(rider_orders_key(rider_id), order_id)
            continue
        await publish(
            redis, order_id, "location", {"lat": lat, "lng": lng, "observed_at": iso(observed_at)}
        )
        eta = estimate(
            status=track["status"],
            rider=(lat, lng),
            rider_fresh=True,
            restaurant=(float(track["rlat"]), float(track["rlng"])),
            drop=(float(track["dlat"]), float(track["dlng"])),
        )
        if str(eta.eta_minutes) != track.get("eta"):  # only publish when the minute changes
            await publish(redis, order_id, "eta", eta.as_dict())
            await redis.hset(track_key(order_id), "eta", str(eta.eta_minutes))
        published += 1
    return published
