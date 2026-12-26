"""Current rider positions in Redis. Not authoritative for anything except "where is the rider now".

Keys:
  riders:locations   GEO set of riders believed online (dispatch searches only this)
  riders:last_known  GEO set of every recent position (for "last seen at ..." answers)
  riders:last_seen   sorted set, score = server unix time of the last ping
The offline sweep evicts silent riders from riders:locations, so stale entries can never
crowd fresh riders out of a bounded GEOSEARCH.
Each ping is one pipelined round trip with O(log N) writes; Postgres is not touched.
"""

import time
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from redis.asyncio import Redis

from app.config import get_settings

GEO_KEY = "riders:locations"
LAST_KNOWN_KEY = "riders:last_known"
LAST_SEEN_KEY = "riders:last_seen"
# Last known positions are kept this long after a rider goes silent (for "last seen at" answers).
POSITION_RETENTION_SECONDS = 3600


@dataclass(frozen=True, slots=True)
class PingResult:
    observed_at: float
    came_online: bool  # True when the previous ping was missing or older than the offline cutoff


@dataclass(frozen=True, slots=True)
class Candidate:
    rider_id: UUID
    distance_m: float
    last_seen: float


@dataclass(frozen=True, slots=True)
class RiderLocation:
    lat: float
    lng: float
    observed_at: float
    age_seconds: float
    fresh: bool


def offline_cutoff(now: float) -> float:
    return now - get_settings().rider_offline_seconds


async def record_ping(redis: Redis, rider_id: UUID, lat: float, lng: float) -> PingResult:
    now = time.time()  # server clock; client timestamps are never trusted
    member = str(rider_id)
    async with redis.pipeline(transaction=False) as pipe:
        pipe.zscore(LAST_SEEN_KEY, member)
        pipe.geoadd(GEO_KEY, (lng, lat, member))  # Redis GEO takes longitude first
        pipe.geoadd(LAST_KNOWN_KEY, (lng, lat, member))
        pipe.zadd(LAST_SEEN_KEY, {member: now})
        previous, *_ = await pipe.execute()
    came_online = previous is None or float(previous) < offline_cutoff(now)
    return PingResult(observed_at=now, came_online=came_online)


async def get_location(redis: Redis, rider_id: UUID) -> RiderLocation | None:
    member = str(rider_id)
    async with redis.pipeline(transaction=False) as pipe:
        pipe.geopos(LAST_KNOWN_KEY, member)
        pipe.zscore(LAST_SEEN_KEY, member)
        positions, seen = await pipe.execute()
    position = positions[0] if positions else None
    if position is None or seen is None:
        return None
    now = time.time()
    lng, lat = position
    return RiderLocation(
        lat=float(lat),
        lng=float(lng),
        observed_at=float(seen),
        age_seconds=max(0.0, now - float(seen)),
        fresh=float(seen) >= offline_cutoff(now),
    )


async def is_online(redis: Redis, rider_id: UUID) -> bool:
    seen = await redis.zscore(LAST_SEEN_KEY, str(rider_id))
    return seen is not None and float(seen) >= offline_cutoff(time.time())


async def nearby_fresh(
    redis: Redis, lat: float, lng: float, radius_km: float, limit: int = 100
) -> list[Candidate]:
    """Nearest-first riders within the radius that pinged within the offline window.

    GEOSEARCH narrows to the radius (no scan of all riders); freshness is checked in one
    ZMSCORE. Capacity and availability are checked against Postgres by the caller.
    """
    hits = await redis.geosearch(
        GEO_KEY,
        longitude=lng,
        latitude=lat,
        radius=radius_km,
        unit="km",
        sort="ASC",
        count=limit,
        withdist=True,
    )
    if not hits:
        return []
    # With withdist=True and decode_responses, each hit is [member, distance_km].
    pairs = cast(list[tuple[str, float]], hits)
    members = [member for member, _ in pairs]
    seen = await redis.zmscore(LAST_SEEN_KEY, members)
    cutoff = offline_cutoff(time.time())
    return [
        Candidate(rider_id=UUID(member), distance_m=float(dist_km) * 1000, last_seen=float(s))
        for (member, dist_km), s in zip(pairs, seen, strict=True)
        if s is not None and float(s) >= cutoff
    ]


async def evict_stale(redis: Redis, now: float | None = None) -> list[UUID]:
    """Remove riders silent past the offline cutoff from the dispatch GEO set; return them.

    Their last known position stays in riders:last_known until the retention purge.
    """
    cutoff = offline_cutoff(time.time() if now is None else now)
    members = cast(list[str], await redis.zrangebyscore(LAST_SEEN_KEY, "-inf", f"({cutoff}"))
    if members:
        await redis.zrem(GEO_KEY, *members)
    return [UUID(m) for m in members]


async def purge_expired_positions(redis: Redis, now: float | None = None) -> int:
    """Forget positions silent for longer than the retention window."""
    cutoff = (time.time() if now is None else now) - POSITION_RETENTION_SECONDS
    members = await redis.zrangebyscore(LAST_SEEN_KEY, "-inf", f"({cutoff}")
    if not members:
        return 0
    async with redis.pipeline(transaction=False) as pipe:
        pipe.zrem(GEO_KEY, *members)
        pipe.zrem(LAST_KNOWN_KEY, *members)
        pipe.zrem(LAST_SEEN_KEY, *members)
        await pipe.execute()
    return len(members)
