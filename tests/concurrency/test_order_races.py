"""Real races: requests run concurrently on separate DB connections against real Postgres."""

import asyncio

from app.core.outbox import OutboxEvent
from app.modules.orders.models import IdempotencyRecord, Order
from tests.helpers import (
    bearer,
    count,
    make_actors,
    mark_paid,
    order_body,
    place_order,
    status_events,
)

N = 15


async def test_concurrent_same_idempotency_key_creates_one_order(client):
    actors = await make_actors(client, restaurants=1, customers=1)
    customer, restaurant = actors["customers"][0], actors["restaurants"][0]
    headers = {**bearer(customer["token"]), "Idempotency-Key": "race-key"}

    responses = await asyncio.gather(
        *[
            client.post("/api/orders", json=order_body(restaurant["id"]), headers=headers)
            for _ in range(N)
        ]
    )

    assert sorted(r.status_code for r in responses) == [200] * (N - 1) + [201]
    assert len({r.json()["id"] for r in responses}) == 1
    assert await count(Order) == 1
    assert await count(IdempotencyRecord) == 1


async def test_concurrent_same_transition_applies_once(client):
    actors = await make_actors(client, restaurants=1, customers=1)
    order = await place_order(client, actors["customers"][0], actors["restaurants"][0])
    await mark_paid(order["id"])
    headers = bearer(actors["restaurants"][0]["token"])
    url = f"/api/orders/{order['id']}/status"

    responses = await asyncio.gather(
        *[client.post(url, json={"status": "ACCEPTED"}, headers=headers) for _ in range(N)]
    )

    assert all(r.status_code == 200 for r in responses)
    assert await status_events(order["id"]) == [(None, "PLACED"), ("PLACED", "ACCEPTED")]
    assert await count(OutboxEvent) == 1


async def test_conflicting_transitions_serialise(client):
    """READY and CANCELLED race from ACCEPTED: exactly one wins, the other sees its result."""
    actors = await make_actors(client, restaurants=1, customers=1)
    order = await place_order(client, actors["customers"][0], actors["restaurants"][0])
    await mark_paid(order["id"])
    headers = bearer(actors["restaurants"][0]["token"])
    url = f"/api/orders/{order['id']}/status"
    await client.post(url, json={"status": "ACCEPTED"}, headers=headers)

    targets = ["READY", "CANCELLED"] * (N // 2)
    responses = await asyncio.gather(
        *[client.post(url, json={"status": t}, headers=headers) for t in targets]
    )

    events = await status_events(order["id"])
    assert len(events) == 3  # created, accepted, and exactly one of READY/CANCELLED
    winner = events[-1][1]
    # Losers are validated against the winner's committed state:
    # after READY, a restaurant may not cancel (admin-only); after CANCELLED, nothing moves.
    loser_code = {"READY": "TRANSITION_FORBIDDEN", "CANCELLED": "INVALID_TRANSITION"}[winner]
    for target, r in zip(targets, responses, strict=True):
        if target == winner:
            assert r.status_code == 200
        else:
            assert r.json()["error"]["code"] == loser_code
