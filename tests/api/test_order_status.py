import pytest
from sqlalchemy import select

from app.core.outbox import OutboxEvent
from app.database import SessionLocal
from tests.helpers import admin_token, bearer, make_actors, pay, place_order, status_events


@pytest.fixture
async def ctx(client):
    actors = await make_actors(client, riders=1, restaurants=2, customers=2)
    customer, restaurant = actors["customers"][0], actors["restaurants"][0]
    order = await place_order(client, customer, restaurant)
    return {
        "order": order,
        "customer": customer,
        "other_customer": actors["customers"][1],
        "restaurant": restaurant,
        "other_restaurant": actors["restaurants"][1],
        "rider": actors["riders"][0],
        "admin": {"token": await admin_token()},
    }


async def _set(client, ctx, actor: str, status: str):
    return await client.post(
        f"/api/orders/{ctx['order']['id']}/status",
        json={"status": status},
        headers=bearer(ctx[actor]["token"]),
    )


async def test_restaurant_flow_writes_events_and_outbox(client, ctx):
    await pay(client, ctx["order"])
    r = await _set(client, ctx, "restaurant", "ACCEPTED")
    assert r.status_code == 200 and r.json()["status"] == "ACCEPTED"
    r = await _set(client, ctx, "restaurant", "READY")
    assert r.status_code == 200
    assert r.json()["dispatch_status"] == "SEARCHING"
    assert r.json()["version"] == 3

    assert await status_events(ctx["order"]["id"]) == [
        (None, "PLACED"),
        ("PLACED", "ACCEPTED"),
        ("ACCEPTED", "READY"),
    ]
    async with SessionLocal() as s:
        outbox = (await s.scalars(select(OutboxEvent).order_by(OutboxEvent.id))).all()
    assert [e.payload["to"] for e in outbox] == ["ACCEPTED", "READY"]
    assert all(e.published_at is None for e in outbox)


async def test_accept_requires_payment(client, ctx):
    r = await _set(client, ctx, "restaurant", "ACCEPTED")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "PAYMENT_REQUIRED"


async def test_illegal_skip_is_rejected(client, ctx):
    await pay(client, ctx["order"])
    r = await _set(client, ctx, "restaurant", "READY")
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "INVALID_TRANSITION"
    assert err["details"]["allowed"] == ["ACCEPTED", "CANCELLED"]


async def test_customer_cannot_accept(client, ctx):
    await pay(client, ctx["order"])
    r = await _set(client, ctx, "customer", "ACCEPTED")
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "TRANSITION_FORBIDDEN"


async def test_unknown_status_value(client, ctx):
    r = await _set(client, ctx, "restaurant", "TELEPORTED")
    assert r.status_code == 422


async def test_other_restaurant_and_customer_see_404(client, ctx):
    await pay(client, ctx["order"])
    for actor in ("other_restaurant", "other_customer", "rider"):
        r = await _set(client, ctx, actor, "CANCELLED")
        assert r.status_code == 404, actor


async def test_duplicate_transition_is_idempotent(client, ctx):
    await pay(client, ctx["order"])
    first = await _set(client, ctx, "restaurant", "ACCEPTED")
    again = await _set(client, ctx, "restaurant", "ACCEPTED")
    assert first.status_code == again.status_code == 200
    assert again.json()["version"] == first.json()["version"]
    assert len(await status_events(ctx["order"]["id"])) == 2


async def test_customer_cancels_placed(client, ctx):
    r = await _set(client, ctx, "customer", "CANCELLED")
    assert r.status_code == 200
    assert r.json()["status"] == "CANCELLED"
    assert r.json()["payment_status"] == "PENDING"


async def test_customer_cannot_cancel_after_acceptance(client, ctx):
    await pay(client, ctx["order"])
    await _set(client, ctx, "restaurant", "ACCEPTED")
    r = await _set(client, ctx, "customer", "CANCELLED")
    assert r.status_code == 403


async def test_paid_cancellation_flags_refund(client, ctx):
    await pay(client, ctx["order"])
    await _set(client, ctx, "restaurant", "ACCEPTED")
    r = await _set(client, ctx, "restaurant", "CANCELLED")
    assert r.status_code == 200
    assert r.json()["payment_status"] == "REFUND_REQUIRED"


async def test_only_admin_cancels_ready(client, ctx):
    await pay(client, ctx["order"])
    await _set(client, ctx, "restaurant", "ACCEPTED")
    await _set(client, ctx, "restaurant", "READY")
    assert (await _set(client, ctx, "restaurant", "CANCELLED")).status_code == 403
    r = await _set(client, ctx, "admin", "CANCELLED")
    assert r.status_code == 200
    assert r.json()["dispatch_status"] == "CLOSED"


async def test_terminal_state_is_final(client, ctx):
    await _set(client, ctx, "customer", "CANCELLED")
    r = await _set(client, ctx, "admin", "ACCEPTED")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "INVALID_TRANSITION"


async def test_pickup_requires_an_assigned_rider(client, ctx):
    await pay(client, ctx["order"])
    for status in ("ACCEPTED", "READY"):
        assert (await _set(client, ctx, "admin", status)).status_code == 200
    r = await _set(client, ctx, "admin", "PICKED_UP")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "NO_RIDER_ASSIGNED"
