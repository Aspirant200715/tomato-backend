import time
from uuid import UUID

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select, update

from app.database import SessionLocal
from app.integrations.redis import get_redis
from app.modules.riders import locations
from app.modules.riders.locations import GEO_KEY, LAST_SEEN_KEY
from app.modules.riders.models import Rider
from app.modules.riders.service import eligible_candidates, mark_stale_offline
from tests.helpers import NEAR, bearer, make_actors


@pytest.fixture
async def actors(client):
    return await make_actors(client, riders=3, restaurants=1, customers=1)


async def _ping(client, rider, lat, lng, rider_id=None, **extra):
    return await client.post(
        f"/api/riders/{rider_id or rider['id']}/location",
        json={"lat": lat, "lng": lng, **extra},
        headers=bearer(rider["token"]),
    )


async def _backdate(rider_id: str, seconds: float) -> None:
    await get_redis().zadd(LAST_SEEN_KEY, {rider_id: time.time() - seconds})


async def _status(rider_id: str) -> str:
    async with SessionLocal() as s:
        return await s.scalar(select(Rider.status).where(Rider.id == UUID(rider_id)))


async def test_valid_ping_updates_geo_and_last_seen(client, actors):
    rider = actors["riders"][0]
    r = await _ping(client, rider, 12.9352, 77.6245)
    assert r.status_code == 200
    body = r.json()
    assert body["rider_id"] == rider["id"] and body["online"] is True
    loc = await locations.get_location(get_redis(), UUID(rider["id"]))
    assert loc is not None and loc.fresh
    assert loc.lat == pytest.approx(12.9352, abs=1e-4)
    assert loc.lng == pytest.approx(77.6245, abs=1e-4)


async def test_client_timestamp_is_ignored(client, actors):
    rider = actors["riders"][0]
    await _ping(client, rider, 12.97, 77.59, timestamp=0, observed_at="1999-01-01T00:00:00Z")
    loc = await locations.get_location(get_redis(), UUID(rider["id"]))
    assert loc.age_seconds < 5


@pytest.mark.parametrize(
    "body",
    [
        {"lat": 91, "lng": 77.0},
        {"lat": -90.1, "lng": 77.0},
        {"lat": 12.0, "lng": 180.5},
        {"lat": 12.0, "lng": -181},
        {"lat": 12.0},
        {"lat": "north", "lng": 77.0},
        {},
    ],
)
async def test_invalid_coordinates(client, actors, body):
    rider = actors["riders"][0]
    r = await client.post(
        f"/api/riders/{rider['id']}/location", json=body, headers=bearer(rider["token"])
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_latitude_longitude_aliases(client, actors):
    rider = actors["riders"][0]
    r = await client.post(
        f"/api/riders/{rider['id']}/location",
        json={"latitude": 12.95, "longitude": 77.61},
        headers=bearer(rider["token"]),
    )
    assert r.status_code == 200


async def test_cannot_ping_for_another_rider(client, actors):
    me, other = actors["riders"][0], actors["riders"][1]
    before = await locations.get_location(get_redis(), UUID(other["id"]))
    r = await _ping(client, me, 10.0, 70.0, rider_id=other["id"])
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "RIDER_MISMATCH"
    after = await locations.get_location(get_redis(), UUID(other["id"]))
    assert (after.lat, after.lng, after.observed_at) == (before.lat, before.lng, before.observed_at)


async def test_wrong_role_and_missing_token(client, actors):
    rider_id = actors["riders"][0]["id"]
    r = await _ping(client, actors["customers"][0], 12.9, 77.6, rider_id=rider_id)
    assert r.status_code == 403
    r = await client.post(f"/api/riders/{rider_id}/location", json={"lat": 1, "lng": 1})
    assert r.status_code == 401


async def test_rapid_pings_keep_only_latest(client, actors):
    rider = actors["riders"][0]
    for i in range(20):
        assert (await _ping(client, rider, 12.90 + i * 0.001, 77.60)).status_code == 200
    loc = await locations.get_location(get_redis(), UUID(rider["id"]))
    assert loc.lat == pytest.approx(12.919, abs=1e-4)
    assert await get_redis().zcard(GEO_KEY) == 3  # one entry per rider, never per ping


async def test_stale_rider_excluded_from_nearby(client, actors):
    fresh, stale, _ = actors["riders"]
    await _ping(client, fresh, NEAR["lat"], NEAR["lng"])
    await _ping(client, stale, NEAR["lat"], NEAR["lng"])
    await _backdate(stale["id"], 61)
    found = {
        str(c.rider_id)
        for c in await locations.nearby_fresh(get_redis(), NEAR["lat"], NEAR["lng"], 5)
    }
    assert fresh["id"] in found
    assert stale["id"] not in found


async def test_rider_at_59_seconds_is_still_online(client, actors):
    rider = actors["riders"][0]
    await _ping(client, rider, NEAR["lat"], NEAR["lng"])
    await _backdate(rider["id"], 59)
    assert await locations.is_online(get_redis(), UUID(rider["id"]))
    await _backdate(rider["id"], 61)
    assert not await locations.is_online(get_redis(), UUID(rider["id"]))


async def test_nearest_first_and_radius(client, actors):
    near, mid, far = actors["riders"]
    await _ping(client, near, 12.9716, 77.5950)  # ~40 m
    await _ping(client, mid, 12.9900, 77.5946)  # ~2 km
    await _ping(client, far, 13.2000, 77.5946)  # ~25 km
    found = await locations.nearby_fresh(get_redis(), 12.9716, 77.5946, 5)
    assert [str(c.rider_id) for c in found] == [near["id"], mid["id"]]
    assert found[0].distance_m < 100
    assert 1800 < found[1].distance_m < 2300


async def test_rider_at_capacity_excluded(client, actors):
    full, free, _ = actors["riders"]
    async with SessionLocal() as s:
        await s.execute(update(Rider).where(Rider.id == UUID(full["id"])).values(active_load=2))
        await s.commit()
    candidates = await locations.nearby_fresh(get_redis(), NEAR["lat"], NEAR["lng"], 5)
    async with SessionLocal() as s:
        eligible = {str(c.rider_id) for c in await eligible_candidates(s, candidates)}
    assert full["id"] not in eligible
    assert free["id"] in eligible


async def test_eval_actors_riders_are_dispatchable_immediately(client, actors):
    found = await locations.nearby_fresh(get_redis(), NEAR["lat"], NEAR["lng"], 5)
    assert {str(c.rider_id) for c in found} == {r["id"] for r in actors["riders"]}
    assert [await _status(r["id"]) for r in actors["riders"]] == ["ONLINE"] * 3


async def test_offline_sweep_and_coming_back_online(client, actors):
    rider = actors["riders"][0]
    await _backdate(rider["id"], 120)
    async with SessionLocal() as s:
        assert await mark_stale_offline(s, get_redis()) == 1
    assert await _status(rider["id"]) == "OFFLINE"
    async with SessionLocal() as s:
        assert await mark_stale_offline(s, get_redis()) == 0  # idempotent
    await _ping(client, rider, NEAR["lat"], NEAR["lng"])
    assert await _status(rider["id"]) == "ONLINE"


async def test_positions_purged_after_retention(client, actors):
    rider = actors["riders"][0]
    await _backdate(rider["id"], locations.POSITION_RETENTION_SECONDS + 1)
    assert await locations.purge_expired_positions(get_redis()) == 1
    assert await locations.get_location(get_redis(), UUID(rider["id"])) is None


async def test_redis_unavailable_returns_503(client, actors, monkeypatch):
    async def boom(*_a, **_k):
        raise RedisConnectionError("down")

    monkeypatch.setattr(locations, "record_ping", boom)
    r = await _ping(client, actors["riders"][0], NEAR["lat"], NEAR["lng"])
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert r.headers["retry-after"] == "5"


async def test_stale_riders_cannot_crowd_out_fresh_ones(client, actors):
    """Many silent riders nearer than a fresh one must not hide it from a bounded search."""
    redis = get_redis()
    for i in range(150):  # stale riders right at the search point
        member = f"00000000-0000-0000-0000-{i:012d}"
        await redis.geoadd(GEO_KEY, (NEAR["lng"], NEAR["lat"], member))
        await redis.zadd(LAST_SEEN_KEY, {member: time.time() - 300})
    fresh = actors["riders"][0]
    await _ping(client, fresh, NEAR["lat"] + 0.02, NEAR["lng"])  # ~2 km away

    async with SessionLocal() as s:
        await mark_stale_offline(s, redis)  # the sweep evicts silent riders from the GEO set
    found = await locations.nearby_fresh(redis, NEAR["lat"], NEAR["lng"], 5)
    assert fresh["id"] in {str(c.rider_id) for c in found}
    assert await redis.zcard(GEO_KEY) == 3  # only the online riders remain searchable


async def test_last_known_position_survives_eviction(client, actors):
    rider = actors["riders"][0]
    await _ping(client, rider, 12.95, 77.61)
    await _backdate(rider["id"], 120)
    async with SessionLocal() as s:
        await mark_stale_offline(s, get_redis())
    loc = await locations.get_location(get_redis(), UUID(rider["id"]))
    assert loc is not None and not loc.fresh
    assert loc.lat == pytest.approx(12.95, abs=1e-4)
