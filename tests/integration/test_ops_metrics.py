from uuid import UUID, uuid4

from sqlalchemy import update

from app.database import SessionLocal
from app.modules.riders.models import Rider
from app.workers import dispatch_tasks
from tests.helpers import (
    admin_token,
    bearer,
    make_actors,
    pay,
    ping,
    ready_order,
    webhook_request,
)

URL = "/api/admin/metrics"


async def metrics(client) -> dict:
    r = await client.get(URL, headers=bearer(await admin_token()))
    assert r.status_code == 200, r.text
    return r.json()


async def test_metrics_are_admin_only(client):
    actors = await make_actors(client, riders=1)
    assert (await client.get(URL)).status_code == 401
    for actor in (actors["customers"][0], actors["restaurants"][0], actors["riders"][0]):
        r = await client.get(URL, headers=bearer(actor["token"]))
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "ROLE_FORBIDDEN"


async def test_delivery_flow_shows_up_and_invariants_hold(client):
    actors = await make_actors(client, riders=1)
    rider, customer, restaurant = (
        actors["riders"][0],
        actors["customers"][0],
        actors["restaurants"][0],
    )
    await ping(client, rider, 12.9716, 77.5946)
    order = await ready_order(client, customer, restaurant)
    outcome = await dispatch_tasks.run_dispatch(UUID(order["id"]))
    r = await client.post(
        f"/api/riders/{rider['id']}/offers/{outcome.offer_id}/accept",
        headers=bearer(rider["token"]),
    )
    assert r.status_code == 200, r.text

    # One forged and one replayed webhook.
    raw, headers = webhook_request(f"evt_{uuid4().hex}", order["id"], order["total"], secret="x")
    assert (
        await client.post("/api/payments/webhook", content=raw, headers=headers)
    ).status_code == 401
    event_id = f"evt_{uuid4().hex}"
    await pay(client, order, event_id)
    await pay(client, order, event_id)

    m = await metrics(client)
    assert all(v == 0 for v in m["invariants"].values()), m["invariants"]
    assert m["counts"]["offer:ACCEPTED"] == 1
    assert m["counts"]["dispatch:ASSIGNED"] == 1
    latency = m["dispatch_latency_seconds"]
    assert latency["ready_to_first_offer"]["count"] == 1
    assert latency["ready_to_assigned"]["count"] == 1
    assert latency["ready_to_assigned"]["p50"] >= 0
    assert m["riders"]["fresh_location"] == 1
    assert m["counters"]["webhook_rejected"] == 1
    assert m["counters"]["webhook_duplicate"] == 1


async def test_invariant_check_detects_corrupted_load(client):
    actors = await make_actors(client, riders=1)
    async with SessionLocal() as s:
        await s.execute(
            update(Rider).where(Rider.id == UUID(actors["riders"][0]["id"])).values(active_load=1)
        )
        await s.commit()
    assert (await metrics(client))["invariants"]["riders_load_mismatch"] == 1


async def test_window_is_validated(client):
    r = await client.get(f"{URL}?window_minutes=0", headers=bearer(await admin_token()))
    assert r.status_code == 422
