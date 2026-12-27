import math
from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import func, select, update

from app.core.outbox import OutboxEvent, publish_pending
from app.database import SessionLocal
from app.modules.dispatch import service
from app.modules.dispatch.models import Assignment, OfferStatus, RiderOffer
from app.modules.orders.models import Order, OrderEvent
from app.modules.restaurants.models import Restaurant
from app.modules.riders.models import Rider
from app.workers import dispatch_tasks
from app.workers.outbox_tasks import route_event
from tests.helpers import admin_token, bearer, make_actors, ping, ready_order


def offset(lat: float, lng: float, km_north: float) -> tuple[float, float]:
    return lat + km_north / 111.32, lng


async def restaurant_location(restaurant_id: str) -> tuple[float, float]:
    async with SessionLocal() as s:
        r = await s.get(Restaurant, UUID(restaurant_id))
        return r.latitude, r.longitude


async def dispatch(order_id: str) -> service.DispatchOutcome:
    return await dispatch_tasks.run_dispatch(UUID(order_id))


async def offers(client, rider) -> list[dict]:
    r = await client.get(f"/api/riders/{rider['id']}/offers", headers=bearer(rider["token"]))
    assert r.status_code == 200, r.text
    return r.json()["offers"]


async def accept(client, rider, offer_id):
    return await client.post(
        f"/api/riders/{rider['id']}/offers/{offer_id}/accept", headers=bearer(rider["token"])
    )


async def force_expire(offer_id) -> None:
    async with SessionLocal() as s:
        await s.execute(
            update(RiderOffer)
            .where(RiderOffer.id == UUID(str(offer_id)))
            .values(expires_at=func.now() - timedelta(seconds=1))
        )
        await s.commit()


async def load_of(rider_id: str) -> int:
    async with SessionLocal() as s:
        return await s.scalar(select(Rider.active_load).where(Rider.id == UUID(rider_id)))


async def order_of(order_id: str) -> Order:
    async with SessionLocal() as s:
        return await s.get(Order, UUID(order_id))


async def offer_status(offer_id) -> str:
    async with SessionLocal() as s:
        return await s.scalar(select(RiderOffer.status).where(RiderOffer.id == UUID(str(offer_id))))


@pytest.fixture
async def world(client):
    """Three riders at 0.3 km, 1 km and 3 km from the restaurant; one paid READY order."""
    actors = await make_actors(client, riders=3, restaurants=1, customers=1, capacity=2)
    restaurant = actors["restaurants"][0]
    lat, lng = await restaurant_location(restaurant["id"])
    near, mid, far = actors["riders"]
    for rider, km in ((near, 0.3), (mid, 1.0), (far, 3.0)):
        await ping(client, rider, *offset(lat, lng, km))
    order = await ready_order(client, actors["customers"][0], restaurant)
    return {
        "order": order,
        "near": near,
        "mid": mid,
        "far": far,
        "restaurant": restaurant,
        "customer": actors["customers"][0],
        "rest_loc": (lat, lng),
    }


async def test_ready_goes_through_outbox_to_a_dispatch_job(client, world, queued):
    assert ("outbox", "") in queued  # READY kicked the publisher
    async with SessionLocal() as s:
        assert await publish_pending(s, route_event) == 2  # ACCEPTED and READY transitions
    assert ("dispatch", world["order"]["id"]) in queued
    queued.clear()
    async with SessionLocal() as s:
        assert await publish_pending(s, route_event) == 0  # nothing is published twice
    assert queued == []
    async with SessionLocal() as s:
        assert await s.scalar(select(func.count()).where(OutboxEvent.published_at.is_(None))) == 0


async def test_nearest_rider_gets_the_offer(client, world, queued):
    outcome = await dispatch(world["order"]["id"])
    assert outcome.result == "offered"
    assert str(outcome.rider_id) == world["near"]["id"]
    assert ("expire", str(outcome.offer_id)) in queued

    listed = await offers(client, world["near"])
    assert listed == [{"offer_id": str(outcome.offer_id), "order_id": world["order"]["id"]}]
    assert await offers(client, world["mid"]) == []
    order = await order_of(world["order"]["id"])
    assert order.dispatch_status == "OFFERED" and order.dispatch_attempts == 1


async def test_offer_expires_after_ttl(client, world):
    outcome = await dispatch(world["order"]["id"])
    async with SessionLocal() as s:
        offer = await s.get(RiderOffer, outcome.offer_id)
        ttl = (offer.expires_at - offer.created_at).total_seconds()
    assert math.isclose(ttl, 30, abs_tol=1)


async def test_full_delivery_flow_releases_capacity_once(client, world):
    outcome = await dispatch(world["order"]["id"])
    rider = world["near"]
    r = await accept(client, rider, outcome.offer_id)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ACCEPTED"
    assert await load_of(rider["id"]) == 1
    assert (await order_of(world["order"]["id"])).dispatch_status == "ASSIGNED"
    assert await offers(client, rider) == []

    url = f"/api/orders/{world['order']['id']}"
    assert (await client.get(url, headers=bearer(rider["token"]))).status_code == 200
    for status in ("PICKED_UP", "DELIVERED"):
        r = await client.post(
            f"{url}/status", json={"status": status}, headers=bearer(rider["token"])
        )
        assert r.status_code == 200, r.text
    assert await load_of(rider["id"]) == 0
    async with SessionLocal() as s:
        assignment = await s.scalar(select(Assignment))
    assert assignment.status == "COMPLETED" and assignment.completed_at is not None

    again = await client.post(
        f"{url}/status", json={"status": "DELIVERED"}, headers=bearer(rider["token"])
    )
    assert again.status_code == 200
    assert await load_of(rider["id"]) == 0  # never released twice


async def test_timeout_moves_offer_to_next_rider(client, world, queued):
    first = await dispatch(world["order"]["id"])
    await force_expire(first.offer_id)
    queued.clear()
    await dispatch_tasks.run_expiry(first.offer_id)
    assert await offer_status(first.offer_id) == "EXPIRED"
    assert queued == [("dispatch", world["order"]["id"])]

    second = await dispatch(world["order"]["id"])
    assert str(second.rider_id) == world["mid"]["id"]
    assert await offers(client, world["near"]) == []


async def test_expiry_job_before_deadline_is_a_no_op(client, world):
    outcome = await dispatch(world["order"]["id"])
    await dispatch_tasks.run_expiry(outcome.offer_id)  # fired early
    assert await offer_status(outcome.offer_id) == "PENDING"


async def test_decline_moves_offer_to_next_rider(client, world, queued):
    first = await dispatch(world["order"]["id"])
    rider = world["near"]
    queued.clear()
    r = await client.post(
        f"/api/riders/{rider['id']}/offers/{first.offer_id}/decline", headers=bearer(rider["token"])
    )
    assert r.status_code == 200
    assert queued == [("dispatch", world["order"]["id"])]
    second = await dispatch(world["order"]["id"])
    assert str(second.rider_id) == world["mid"]["id"]
    r = await accept(client, rider, first.offer_id)
    assert r.status_code == 409 and r.json()["error"]["code"] == "OFFER_NOT_PENDING"


async def test_late_accept_is_rejected_and_reserves_nothing(client, world, queued):
    outcome = await dispatch(world["order"]["id"])
    await force_expire(outcome.offer_id)  # expired, but the expiry job has not run yet
    queued.clear()
    r = await accept(client, world["near"], outcome.offer_id)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "OFFER_EXPIRED"
    assert await offer_status(outcome.offer_id) == "EXPIRED"
    assert await load_of(world["near"]["id"]) == 0
    async with SessionLocal() as s:
        assert await s.scalar(select(func.count()).select_from(Assignment)) == 0
    assert queued == [("dispatch", world["order"]["id"])]  # moves on immediately


async def test_accept_guards(client, world):
    outcome = await dispatch(world["order"]["id"])
    near, mid = world["near"], world["mid"]

    # another rider cannot accept (or even see) this offer
    r = await accept(client, mid, outcome.offer_id)
    assert r.status_code == 404 and r.json()["error"]["code"] == "OFFER_NOT_FOUND"
    r = await client.post(
        f"/api/riders/{near['id']}/offers/{outcome.offer_id}/accept", headers=bearer(mid["token"])
    )
    assert r.status_code == 403
    r = await client.get(f"/api/riders/{near['id']}/offers", headers=bearer(mid["token"]))
    assert r.status_code == 403

    # offline rider cannot accept
    from app.integrations.redis import get_redis
    from app.modules.riders.locations import LAST_SEEN_KEY

    await get_redis().zadd(LAST_SEEN_KEY, {near["id"]: 0})
    r = await accept(client, near, outcome.offer_id)
    assert r.status_code == 409 and r.json()["error"]["code"] == "RIDER_OFFLINE"

    await ping(client, near, *offset(*world["rest_loc"], 0.3))
    assert (await accept(client, near, outcome.offer_id)).status_code == 200
    r = await accept(client, near, outcome.offer_id)
    assert r.status_code == 409 and r.json()["error"]["code"] == "OFFER_NOT_PENDING"


async def test_no_rider_nearby_then_rider_appears(client, world):
    lat, lng = world["rest_loc"]
    for rider in (world["near"], world["mid"], world["far"]):
        await ping(client, rider, *offset(lat, lng, 50))  # all 50 km away
    outcome = await dispatch(world["order"]["id"])
    assert outcome.result == "no_rider"
    assert (await order_of(world["order"]["id"])).dispatch_status == "NO_RIDER"
    async with SessionLocal() as s:
        types = list(
            await s.scalars(
                select(OrderEvent.event_type).where(OrderEvent.event_type.like("dispatch.%"))
            )
        )
    assert types == ["dispatch.no_rider"]

    # the retry sweep picks it up once the grace period has passed
    async with SessionLocal() as s:
        await s.execute(update(Order).values(updated_at=func.now() - timedelta(seconds=10)))
        await s.commit()
        assert await service.orders_needing_dispatch(s) == [UUID(world["order"]["id"])]

    await ping(client, world["mid"], *offset(lat, lng, 0.5))
    outcome = await dispatch(world["order"]["id"])
    assert outcome.result == "offered" and str(outcome.rider_id) == world["mid"]["id"]


async def test_radius_expansion(client, world):
    lat, lng = world["rest_loc"]
    await ping(client, world["near"], *offset(lat, lng, 50))
    await ping(client, world["mid"], *offset(lat, lng, 50))
    await ping(client, world["far"], *offset(lat, lng, 8))  # outside 5 km, inside 10 km
    outcome = await dispatch(world["order"]["id"])
    assert str(outcome.rider_id) == world["far"]["id"]
    async with SessionLocal() as s:
        assert (await s.get(RiderOffer, outcome.offer_id)).radius_km == 10


async def test_full_rider_is_skipped(client, world):
    async with SessionLocal() as s:
        await s.execute(
            update(Rider).where(Rider.id == UUID(world["near"]["id"])).values(active_load=2)
        )
        await s.commit()
    outcome = await dispatch(world["order"]["id"])
    assert str(outcome.rider_id) == world["mid"]["id"]


async def test_pending_offers_count_against_capacity(client, world):
    """A capacity-1 rider holding one pending offer is not offered a second order."""
    async with SessionLocal() as s:
        await s.execute(
            update(Rider).where(Rider.id == UUID(world["near"]["id"])).values(capacity=1)
        )
        await s.commit()
    first = await dispatch(world["order"]["id"])
    assert str(first.rider_id) == world["near"]["id"]
    second_order = await ready_order(client, world["customer"], world["restaurant"])
    second = await dispatch(second_order["id"])
    assert str(second.rider_id) == world["mid"]["id"]


async def test_duplicate_dispatch_job_is_harmless(client, world):
    first = await dispatch(world["order"]["id"])
    again = await dispatch(world["order"]["id"])
    assert first.result == "offered"
    assert (again.result, again.reason) == ("skipped", "offer_pending")
    async with SessionLocal() as s:
        assert await s.scalar(select(func.count()).select_from(RiderOffer)) == 1


async def test_dispatch_skips_orders_not_ready(client, world):
    admin = await admin_token()
    await client.post(
        f"/api/orders/{world['order']['id']}/status",
        json={"status": "CANCELLED"},
        headers=bearer(admin),
    )
    outcome = await dispatch(world["order"]["id"])
    assert (outcome.result, outcome.reason) == ("skipped", "order_not_ready")


async def test_cancel_ready_order_cancels_offer(client, world):
    outcome = await dispatch(world["order"]["id"])
    admin = await admin_token()
    r = await client.post(
        f"/api/orders/{world['order']['id']}/status",
        json={"status": "CANCELLED"},
        headers=bearer(admin),
    )
    assert r.status_code == 200
    assert await offer_status(outcome.offer_id) == "CANCELLED"
    assert (await accept(client, world["near"], outcome.offer_id)).status_code == 409


async def test_cancel_after_pickup_releases_capacity(client, world):
    outcome = await dispatch(world["order"]["id"])
    rider = world["near"]
    await accept(client, rider, outcome.offer_id)
    url = f"/api/orders/{world['order']['id']}/status"
    await client.post(url, json={"status": "PICKED_UP"}, headers=bearer(rider["token"]))
    assert await load_of(rider["id"]) == 1
    r = await client.post(url, json={"status": "CANCELLED"}, headers=bearer(await admin_token()))
    assert r.status_code == 200
    assert await load_of(rider["id"]) == 0
    async with SessionLocal() as s:
        assert (await s.scalar(select(Assignment))).status == "CANCELLED"


async def test_only_assigned_rider_progresses_delivery(client, world):
    first = await dispatch(world["order"]["id"])
    await force_expire(first.offer_id)
    await dispatch_tasks.run_expiry(first.offer_id)
    second = await dispatch(world["order"]["id"])
    await accept(client, world["mid"], second.offer_id)

    url = f"/api/orders/{world['order']['id']}/status"
    # near saw an offer once, so the order is visible, but they are not the assigned rider
    r = await client.post(url, json={"status": "PICKED_UP"}, headers=bearer(world["near"]["token"]))
    assert r.status_code == 403 and r.json()["error"]["code"] == "NOT_ASSIGNED_RIDER"
    # far was never involved: the order does not exist for them
    r = await client.post(url, json={"status": "PICKED_UP"}, headers=bearer(world["far"]["token"]))
    assert r.status_code == 404


async def test_sweep_expires_due_offers_and_requeues(client, world, queued):
    outcome = await dispatch(world["order"]["id"])
    await force_expire(outcome.offer_id)
    queued.clear()
    expired, _ = await dispatch_tasks.run_sweep()
    assert expired == 1
    assert await offer_status(outcome.offer_id) == OfferStatus.EXPIRED
    assert ("dispatch", world["order"]["id"]) in queued


async def test_no_surge_when_free_riders_cover_waiting_orders(client, world):
    outcome = await dispatch(world["order"]["id"])
    assert outcome.surge is False
    assert str(outcome.rider_id) == world["near"]["id"]
    async with SessionLocal() as s:
        assert (await s.get(RiderOffer, outcome.offer_id)).radius_km == 5


async def test_surge_widens_radius_and_prefers_the_most_free_slots(client, world):
    """Four orders waiting, three free riders: surge. The nearest rider already carries an
    order, so the next idle rider is offered first and the full radius is recorded."""
    for _ in range(3):
        await ready_order(client, world["customer"], world["restaurant"])
    async with SessionLocal() as s:
        await s.execute(
            update(Rider).where(Rider.id == UUID(world["near"]["id"])).values(active_load=1)
        )
        await s.commit()

    outcome = await dispatch(world["order"]["id"])
    assert outcome.surge is True
    assert str(outcome.rider_id) == world["mid"]["id"]  # 2 free slots beats nearer with 1
    async with SessionLocal() as s:
        assert (await s.get(RiderOffer, outcome.offer_id)).radius_km == 10
        event = await s.scalar(
            select(OrderEvent).where(
                OrderEvent.order_id == UUID(world["order"]["id"]),
                OrderEvent.event_type == "dispatch.offered",
            )
        )
        assert event.details["surge"] is True


async def test_stale_or_distant_waiting_orders_do_not_trigger_surge(client, world):
    """Orders that went READY long ago (stuck elsewhere) are not competing for these riders."""
    others = [await ready_order(client, world["customer"], world["restaurant"]) for _ in range(3)]
    async with SessionLocal() as s:
        await s.execute(
            update(Order)
            .where(Order.id.in_([UUID(o["id"]) for o in others]))
            .values(ready_at=func.now() - timedelta(hours=2))
        )
        await s.commit()
    outcome = await dispatch(world["order"]["id"])
    assert outcome.surge is False
    assert str(outcome.rider_id) == world["near"]["id"]
