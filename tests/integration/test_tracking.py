import asyncio
import json
from uuid import UUID

import pytest

from app.core.outbox import publish_pending
from app.database import SessionLocal
from app.integrations.redis import get_redis
from app.modules.restaurants.models import Restaurant
from app.modules.tracking import service as tracking
from app.modules.tracking.stream import stream_key
from app.workers import dispatch_tasks
from app.workers.outbox_tasks import route_event
from tests.helpers import bearer, make_actors, ping, ready_order


async def publish_outbox():
    async with SessionLocal() as s:
        await publish_pending(s, route_event)


def parse(frame: str) -> dict:
    out: dict = {}
    for line in frame.strip().splitlines():
        key, _, value = line.partition(": ")
        out[key] = value
    if "data" in out:
        out["data"] = json.loads(out["data"])
    return out


class Reader:
    """Drives the SSE generator directly (httpx's ASGI transport buffers streams)."""

    def __init__(self, order_id: str, last_event_id: str | None = None):
        self.disconnected = False
        self.gen = tracking.event_stream(
            get_redis(), UUID(order_id), last_event_id, self._is_disconnected
        )

    async def _is_disconnected(self) -> bool:
        return self.disconnected

    async def next(self, wait: float = 6.0) -> dict:
        while True:
            frame = await asyncio.wait_for(self.gen.__anext__(), wait)
            if frame.startswith("retry:"):
                continue
            return {"comment": frame.strip()} if frame.startswith(":") else parse(frame)

    async def next_event(self, name: str, wait: float = 6.0) -> dict:
        while True:
            frame = await self.next(wait)
            if frame.get("event") == name:
                return frame


@pytest.fixture
async def world(client):
    actors = await make_actors(client, riders=2, restaurants=1, customers=2, capacity=2)
    restaurant = actors["restaurants"][0]
    async with SessionLocal() as s:
        r = await s.get(Restaurant, UUID(restaurant["id"]))
        lat, lng = r.latitude, r.longitude
    for rider in actors["riders"]:
        await ping(client, rider, lat + 0.003, lng)
    order = await ready_order(client, actors["customers"][0], restaurant)
    await publish_outbox()
    return {
        "order": order,
        "customer": actors["customers"][0],
        "other_customer": actors["customers"][1],
        "restaurant": restaurant,
        "riders": actors["riders"],
        "rest_loc": (lat, lng),
    }


async def assign(client, world) -> dict:
    outcome = await dispatch_tasks.run_dispatch(UUID(world["order"]["id"]))
    rider = next(r for r in world["riders"] if r["id"] == str(outcome.rider_id))
    r = await client.post(
        f"/api/riders/{rider['id']}/offers/{outcome.offer_id}/accept",
        headers=bearer(rider["token"]),
    )
    assert r.status_code == 200
    await publish_outbox()
    return rider


async def test_snapshot_before_any_rider_is_honest(client, world):
    r = await client.get(
        f"/api/orders/{world['order']['id']}/tracking", headers=bearer(world["customer"]["token"])
    )
    assert r.status_code == 200
    snap = r.json()
    assert snap["status"] == "READY" and snap["rider"] is None
    assert snap["eta"]["eta_minutes"] is None
    assert snap["eta"]["reason"] == "no_rider_assigned"


async def test_snapshot_with_rider_has_location_and_eta(client, world):
    rider = await assign(client, world)
    await ping(client, rider, world["rest_loc"][0] + 0.009, world["rest_loc"][1])  # ~1 km
    snap = (
        await client.get(
            f"/api/orders/{world['order']['id']}/tracking",
            headers=bearer(world["customer"]["token"]),
        )
    ).json()
    assert snap["rider"]["id"] == rider["id"]
    assert snap["rider"]["location"]["fresh"] is True
    assert snap["eta"]["eta_minutes"] >= 1
    assert snap["eta"]["method"] == "straight_line_estimate"


async def test_track_auth(client, world):
    url = f"/api/orders/{world['order']['id']}/track"
    assert (await client.get(url)).status_code == 401
    r = await client.get(url, headers=bearer(world["other_customer"]["token"]))
    assert r.status_code == 404
    r = await client.get(url, headers=bearer(world["restaurant"]["token"]))
    assert r.status_code == 403 and r.json()["error"]["code"] == "TRACKING_FORBIDDEN"
    r = await client.get(url, params={"token": "garbage"})
    assert r.status_code == 401


async def test_stream_snapshot_then_live_location_eta_and_status(client, world):
    reader = Reader(world["order"]["id"])
    snap = await reader.next()
    assert snap["event"] == "snapshot" and snap["data"]["status"] == "READY"
    assert snap["id"]

    rider = await assign(client, world)
    status = await reader.next_event("status")
    assert status["data"]["dispatch_status"] == "ASSIGNED"
    assert status["data"]["rider_id"] == rider["id"]

    await ping(client, rider, world["rest_loc"][0] + 0.005, world["rest_loc"][1])
    loc = await reader.next_event("location")
    assert loc["data"]["lat"] == pytest.approx(world["rest_loc"][0] + 0.005)
    eta = await reader.next_event("eta")
    assert eta["data"]["eta_minutes"] >= 1

    url = f"/api/orders/{world['order']['id']}/status"
    await client.post(url, json={"status": "PICKED_UP"}, headers=bearer(rider["token"]))
    await publish_outbox()
    status = await reader.next_event("status")
    assert status["data"]["status"] == "PICKED_UP"

    await client.post(url, json={"status": "DELIVERED"}, headers=bearer(rider["token"]))
    await publish_outbox()
    final = await reader.next_event("status")
    assert final["data"]["status"] == "DELIVERED"
    with pytest.raises(StopAsyncIteration):
        await reader.next()  # the stream closes after a terminal status


async def test_reconnect_with_last_event_id_replays_only_missed_events(client, world):
    rider = await assign(client, world)
    first = await tracking_stream_publish_ping(client, rider, world, 0.004)
    await tracking_stream_publish_ping(client, rider, world, 0.006)

    reader = Reader(world["order"]["id"], last_event_id=first)
    frame = await reader.next()
    assert frame["event"] in {"location", "eta"}  # no snapshot: lossless replay
    assert frame["id"] > first


async def tracking_stream_publish_ping(client, rider, world, dlat) -> str:
    await ping(client, rider, world["rest_loc"][0] + dlat, world["rest_loc"][1])
    entries = await get_redis().xrevrange(stream_key(world["order"]["id"]), count=1)
    return entries[0][0]


async def test_unknown_last_event_id_falls_back_to_snapshot(client, world):
    reader = Reader(world["order"]["id"], last_event_id="1-0")
    assert (await reader.next())["event"] == "snapshot"


async def test_other_orders_never_receive_this_riders_location(client, world):
    rider = await assign(client, world)
    other = await ready_order(client, world["other_customer"], world["restaurant"])
    await publish_outbox()
    before = await get_redis().xlen(stream_key(other["id"]))
    await ping(client, rider, world["rest_loc"][0] + 0.002, world["rest_loc"][1])
    assert await get_redis().xlen(stream_key(other["id"])) == before
    events = await get_redis().xrange(stream_key(other["id"]))
    assert all(fields["event"] != "location" for _, fields in events)


async def test_unassigned_rider_ping_publishes_nothing(client, world):
    before = await get_redis().xlen(stream_key(world["order"]["id"]))
    await ping(client, world["riders"][0], world["rest_loc"][0], world["rest_loc"][1])
    assert await get_redis().xlen(stream_key(world["order"]["id"])) == before


async def test_heartbeat_and_disconnect_cleanup(client, world, monkeypatch):
    monkeypatch.setattr(tracking, "HEARTBEAT_SECONDS", 0)
    monkeypatch.setattr(tracking, "READ_BLOCK_MS", 50)
    reader = Reader(world["order"]["id"])
    assert (await reader.next())["event"] == "snapshot"
    assert (await reader.next())["comment"] == ": heartbeat"
    reader.disconnected = True
    with pytest.raises(StopAsyncIteration):
        await reader.next()


async def test_delivered_order_stream_sends_snapshot_and_closes(client, world):
    rider = await assign(client, world)
    url = f"/api/orders/{world['order']['id']}/status"
    for status in ("PICKED_UP", "DELIVERED"):
        await client.post(url, json={"status": status}, headers=bearer(rider["token"]))
    r = await client.get(
        f"/api/orders/{world['order']['id']}/track", params={"token": world["customer"]["token"]}
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["x-accel-buffering"] == "no"
    frames = [parse(f) for f in r.text.split("\n\n") if f.startswith("id:")]
    assert frames[0]["event"] == "snapshot"
    assert frames[0]["data"]["status"] == "DELIVERED"
    assert frames[0]["data"]["eta"]["eta_minutes"] == 0


async def test_first_ping_after_accept_is_published_before_outbox_runs(client, world):
    outcome = await dispatch_tasks.run_dispatch(UUID(world["order"]["id"]))
    rider = next(r for r in world["riders"] if r["id"] == str(outcome.rider_id))
    await client.post(
        f"/api/riders/{rider['id']}/offers/{outcome.offer_id}/accept",
        headers=bearer(rider["token"]),
    )
    # no publish_outbox() here on purpose
    await ping(client, rider, world["rest_loc"][0] + 0.001, world["rest_loc"][1])
    events = await get_redis().xrange(stream_key(world["order"]["id"]))
    assert any(fields["event"] == "location" for _, fields in events)
