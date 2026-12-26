"""Dispatch invariants under real races (parallel DB connections against real Postgres).

Invariants checked after every scenario:
  * no order has more than one ACTIVE assignment
  * no rider has active_load > capacity, and active_load == number of ACTIVE assignments
"""

import asyncio
import random
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError

from app.core.outbox import publish_pending
from app.database import SessionLocal
from app.integrations.redis import get_redis
from app.modules.dispatch import service
from app.modules.dispatch.models import Assignment, OfferStatus, RiderOffer
from app.modules.riders.models import Rider
from app.workers import dispatch_tasks
from app.workers.outbox_tasks import route_event
from tests.helpers import bearer, make_actors, ready_order


async def assert_invariants() -> None:
    async with SessionLocal() as s:
        doubles = await s.scalar(
            text(
                "SELECT count(*) FROM (SELECT order_id FROM assignments WHERE status = 'ACTIVE' "
                "GROUP BY order_id HAVING count(*) > 1) d"
            )
        )
        assert doubles == 0, "an order has two active riders"
        mismatched = await s.scalar(
            text(
                "SELECT count(*) FROM riders r WHERE r.active_load > r.capacity OR r.active_load <> "
                "(SELECT count(*) FROM assignments a WHERE a.rider_id = r.id AND a.status = 'ACTIVE')"
            )
        )
        assert mismatched == 0, "rider load exceeds capacity or drifted from assignments"


async def insert_offer(order_id: str, rider_id: str, ttl: float = 30) -> UUID:
    """Create a PENDING offer directly, simulating offers made before a race."""
    async with SessionLocal() as s:
        offer = RiderOffer(
            id=uuid4(),
            order_id=UUID(order_id),
            rider_id=UUID(rider_id),
            status=OfferStatus.PENDING,
            distance_m=100,
            radius_km=5,
            expires_at=func.clock_timestamp() + timedelta(seconds=ttl),
        )
        s.add(offer)
        await s.commit()
        return offer.id


async def accept(client, rider, offer_id):
    return await client.post(
        f"/api/riders/{rider['id']}/offers/{offer_id}/accept", headers=bearer(rider["token"])
    )


@pytest.fixture
async def actors(client):
    return await make_actors(client, riders=4, restaurants=1, customers=1, capacity=2)


async def test_parallel_dispatch_workers_create_one_offer(client, actors):
    order = await ready_order(client, actors["customers"][0], actors["restaurants"][0])
    outcomes = await asyncio.gather(
        *[dispatch_tasks.run_dispatch(UUID(order["id"])) for _ in range(10)]
    )
    assert [o.result for o in outcomes].count("offered") == 1
    async with SessionLocal() as s:
        assert await s.scalar(select(func.count()).select_from(RiderOffer)) == 1


async def test_same_offer_accepted_concurrently_succeeds_once(client, actors):
    order = await ready_order(client, actors["customers"][0], actors["restaurants"][0])
    outcome = await dispatch_tasks.run_dispatch(UUID(order["id"]))
    rider = next(r for r in actors["riders"] if r["id"] == str(outcome.rider_id))

    responses = await asyncio.gather(*[accept(client, rider, outcome.offer_id) for _ in range(10)])

    assert sorted(r.status_code for r in responses) == [200] + [409] * 9
    async with SessionLocal() as s:
        assert await s.scalar(select(func.count()).select_from(Assignment)) == 1
        assert await s.scalar(select(Rider.active_load).where(Rider.id == outcome.rider_id)) == 1
    await assert_invariants()


async def test_more_orders_than_capacity_never_overbooks(client, actors):
    """Five offers to one capacity-2 rider, all accepted at once: exactly two succeed."""
    rider = actors["riders"][0]
    orders = [
        await ready_order(client, actors["customers"][0], actors["restaurants"][0])
        for _ in range(5)
    ]
    offer_ids = [await insert_offer(o["id"], rider["id"]) for o in orders]

    responses = await asyncio.gather(*[accept(client, rider, oid) for oid in offer_ids])

    codes = sorted(r.status_code for r in responses)
    assert codes == [200, 200, 409, 409, 409]
    assert {r.json()["error"]["code"] for r in responses if r.status_code == 409} == {
        "RIDER_AT_CAPACITY"
    }
    async with SessionLocal() as s:
        assert await s.scalar(select(Rider.active_load).where(Rider.id == UUID(rider["id"]))) == 2
    await assert_invariants()


async def test_two_orders_compete_for_last_slot(client, actors):
    rider = actors["riders"][0]
    async with SessionLocal() as s:
        await s.execute(update(Rider).where(Rider.id == UUID(rider["id"])).values(capacity=1))
        await s.commit()
    a = await ready_order(client, actors["customers"][0], actors["restaurants"][0])
    b = await ready_order(client, actors["customers"][0], actors["restaurants"][0])
    offers = [await insert_offer(a["id"], rider["id"]), await insert_offer(b["id"], rider["id"])]

    responses = await asyncio.gather(*[accept(client, rider, o) for o in offers])

    assert sorted(r.status_code for r in responses) == [200, 409]
    await assert_invariants()


async def test_accept_racing_expiry_has_one_winner(client, actors):
    """Offers expiring right now: accept and the expiry job race on the same row."""
    rider = actors["riders"][0]
    async with SessionLocal() as s:
        await s.execute(update(Rider).where(Rider.id == UUID(rider["id"])).values(capacity=10))
        await s.commit()
    results = []
    for _ in range(8):
        order = await ready_order(client, actors["customers"][0], actors["restaurants"][0])
        offer_id = await insert_offer(order["id"], rider["id"], ttl=0.05)
        await asyncio.sleep(random.uniform(0.03, 0.07))  # land on either side of the deadline
        accepted, _ = await asyncio.gather(
            accept(client, rider, offer_id), dispatch_tasks.run_expiry(offer_id)
        )
        async with SessionLocal() as s:
            status = await s.scalar(select(RiderOffer.status).where(RiderOffer.id == offer_id))
            assigned = await s.scalar(
                select(func.count()).select_from(Assignment).where(Assignment.offer_id == offer_id)
            )
        if accepted.status_code == 200:
            assert (status, assigned) == ("ACCEPTED", 1)
        else:
            assert accepted.json()["error"]["code"] == "OFFER_EXPIRED"
            assert (status, assigned) == ("EXPIRED", 0)
        results.append(status)
    await assert_invariants()
    assert set(results) <= {"ACCEPTED", "EXPIRED"}


async def test_concurrent_outbox_publishers_route_each_event_once(client, actors, queued):
    orders = [
        await ready_order(client, actors["customers"][0], actors["restaurants"][0])
        for _ in range(5)
    ]
    queued.clear()

    async def publish():
        async with SessionLocal() as s:
            return await publish_pending(s, route_event)

    counts = await asyncio.gather(*[publish() for _ in range(4)])
    assert sum(counts) == 10  # 5 orders x (ACCEPTED, READY), each claimed by exactly one publisher
    dispatch_jobs = sorted(job for kind, job in queued if kind == "dispatch")
    assert dispatch_jobs == sorted(o["id"] for o in orders)


async def test_duplicate_jobs_after_outbox_redelivery(client, actors):
    """At-least-once delivery: the same dispatch job arriving 3 times makes one offer."""
    order = await ready_order(client, actors["customers"][0], actors["restaurants"][0])
    for _ in range(3):
        await asyncio.gather(*[dispatch_tasks.run_dispatch(UUID(order["id"])) for _ in range(3)])
    async with SessionLocal() as s:
        assert await s.scalar(select(func.count()).select_from(RiderOffer)) == 1


async def test_database_rejects_invariant_violations_directly(client, actors):
    """Even buggy application code cannot break the invariants: the schema refuses."""
    order = await ready_order(client, actors["customers"][0], actors["restaurants"][0])
    r1, r2 = actors["riders"][0], actors["riders"][1]
    await insert_offer(order["id"], r1["id"])
    with pytest.raises(IntegrityError):
        await insert_offer(order["id"], r2["id"])  # second PENDING offer for one order

    async with SessionLocal() as s:
        o1 = RiderOffer(
            id=uuid4(),
            order_id=UUID(order["id"]),
            rider_id=UUID(r1["id"]),
            status="ACCEPTED",
            distance_m=1,
            radius_km=5,
            expires_at=func.now(),
        )
        o2 = RiderOffer(
            id=uuid4(),
            order_id=UUID(order["id"]),
            rider_id=UUID(r2["id"]),
            status="ACCEPTED",
            distance_m=1,
            radius_km=5,
            expires_at=func.now(),
        )
        s.add_all([o1, o2])
        await s.flush()
        s.add(Assignment(order_id=UUID(order["id"]), rider_id=UUID(r1["id"]), offer_id=o1.id))
        await s.flush()
        s.add(Assignment(order_id=UUID(order["id"]), rider_id=UUID(r2["id"]), offer_id=o2.id))
        with pytest.raises(IntegrityError):
            await s.flush()  # second ACTIVE assignment for one order

    async with SessionLocal() as s:
        with pytest.raises(IntegrityError):
            await s.execute(update(Rider).where(Rider.id == UUID(r1["id"])).values(active_load=3))


async def test_randomised_load_keeps_invariants(client):
    """6 riders (capacity 2) and 20 READY orders: repeated parallel dispatch and acceptance."""
    actors = await make_actors(client, riders=6, restaurants=2, customers=3, capacity=2)
    riders = {r["id"]: r for r in actors["riders"]}
    orders = [
        await ready_order(
            client, random.choice(actors["customers"]), random.choice(actors["restaurants"])
        )
        for _ in range(20)
    ]

    for _ in range(4):
        await asyncio.gather(*[dispatch_tasks.run_dispatch(UUID(o["id"])) for o in orders])
        async with SessionLocal() as s:
            pending = (
                await s.execute(
                    select(RiderOffer.id, RiderOffer.rider_id).where(RiderOffer.status == "PENDING")
                )
            ).all()
        # every rider hammers accept on each of their offers several times, all at once
        await asyncio.gather(
            *[accept(client, riders[str(rid)], oid) for oid, rid in pending for _ in range(3)]
        )
        await assert_invariants()

    async with SessionLocal() as s:
        active = await s.scalar(
            select(func.count()).select_from(Assignment).where(Assignment.status == "ACTIVE")
        )
    assert active == 12  # total capacity 6 x 2, all filled, none exceeded
    assert await get_redis().ping()


async def test_close_assignment_twice_releases_once(client, actors):
    order = await ready_order(client, actors["customers"][0], actors["restaurants"][0])
    outcome = await dispatch_tasks.run_dispatch(UUID(order["id"]))
    rider = next(r for r in actors["riders"] if r["id"] == str(outcome.rider_id))
    assert (await accept(client, rider, outcome.offer_id)).status_code == 200

    async def close():
        async with SessionLocal() as s:
            await s.execute(select(Rider.id).limit(0))
            released = await service.close_assignment(s, UUID(order["id"]), completed=True)
            await s.commit()
            return released

    results = await asyncio.gather(*[close() for _ in range(5)])
    assert sum(r is not None for r in results) == 1
    await assert_invariants()
