"""Dispatch: offer READY orders to the nearest available rider, one 30 s offer at a time.

Correctness rests on Postgres, never on Redis or in-process locks:
  * one PENDING offer per order        -> partial unique index + order row lock
  * one ACTIVE assignment per order    -> partial unique index + order row lock
  * rider load never above capacity    -> CHECK constraint + conditional UPDATE
  * late accept rejected               -> expiry compared to the DB clock inside the transaction
Lock order everywhere: order -> rider -> offer (prevents deadlocks between paths), and
dispatch takes rider locks with SKIP LOCKED, so it never waits while holding an order lock.
Every function re-reads state and acts through conditional updates, so duplicate or
out-of-order jobs are harmless.
"""

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from redis.asyncio import Redis
from sqlalchemy import exists, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.exceptions import Conflict, NotFound
from app.core.outbox import add_outbox_event
from app.core.security import Principal
from app.modules.dispatch.models import Assignment, AssignmentStatus, OfferStatus, RiderOffer
from app.modules.orders.models import Order, OrderEvent
from app.modules.orders.state_machine import DispatchStatus, OrderStatus
from app.modules.restaurants.models import Restaurant
from app.modules.riders import locations
from app.modules.riders.models import Rider
from app.modules.riders.service import ensure_self, spare_capacity
from app.modules.tracking import stream as tracking_stream
from app.workers import queue

logger = logging.getLogger("app.dispatch")
db_now = func.clock_timestamp  # wall clock at statement time (now() is frozen per transaction)
REOFFER_COOLDOWN_SECONDS = 60
RETRY_GRACE_SECONDS = 3
SURGE_WINDOW_MINUTES = 30


class OfferNotFound(NotFound):
    code = "OFFER_NOT_FOUND"
    message = "Offer was not found."


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    result: str  # offered | no_rider | skipped
    reason: str = ""
    offer_id: UUID | None = None
    rider_id: UUID | None = None
    surge: bool = False


# ---------- queries shared with the orders module ----------


async def active_assignment(session: AsyncSession, order_id: UUID) -> Assignment | None:
    return await session.scalar(
        select(Assignment).where(
            Assignment.order_id == order_id, Assignment.status == AssignmentStatus.ACTIVE
        )
    )


async def rider_is_related(session: AsyncSession, order_id: UUID, rider_id: UUID) -> bool:
    """A rider may see an order they were offered or assigned."""
    offered = exists().where(RiderOffer.order_id == order_id, RiderOffer.rider_id == rider_id)
    assigned = exists().where(Assignment.order_id == order_id, Assignment.rider_id == rider_id)
    return bool(await session.scalar(select(offered | assigned)))


def _event(order_id: UUID, event_type: str, **details: object) -> OrderEvent:
    return OrderEvent(
        order_id=order_id,
        event_type=event_type,
        details={k: str(v) if isinstance(v, UUID) else v for k, v in details.items()},
    )


async def _enqueue_dispatch(order_id: UUID) -> None:
    # After commit only. If the broker is down the retry sweep finds the order anyway.
    try:
        await asyncio.to_thread(queue.enqueue_dispatch, order_id)
    except Exception:
        logger.warning("enqueue_dispatch_failed", extra={"order_id": str(order_id)}, exc_info=True)


# ---------- offer creation ----------


async def _lock_order(session: AsyncSession, order_id: UUID) -> Order | None:
    return await session.scalar(
        select(Order)
        .where(Order.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def _pending_offer_count(session: AsyncSession, rider_id: UUID) -> int:
    return (
        await session.scalar(
            select(func.count())
            .select_from(RiderOffer)
            .where(RiderOffer.rider_id == rider_id, RiderOffer.status == OfferStatus.PENDING)
        )
        or 0
    )


async def dispatch_order(session: AsyncSession, redis: Redis, order_id: UUID) -> DispatchOutcome:
    """Create the next offer for a READY order, or record that no rider is available."""
    settings = get_settings()
    order = await _lock_order(session, order_id)
    if order is None or order.status != OrderStatus.READY:
        await session.rollback()
        return DispatchOutcome("skipped", "order_not_ready")
    if await active_assignment(session, order_id) is not None:
        await session.rollback()
        return DispatchOutcome("skipped", "already_assigned")
    pending = await session.scalar(
        select(RiderOffer.id).where(
            RiderOffer.order_id == order_id, RiderOffer.status == OfferStatus.PENDING
        )
    )
    if pending is not None:
        await session.rollback()
        return DispatchOutcome("skipped", "offer_pending")

    restaurant = await session.get(Restaurant, order.restaurant_id)
    assert restaurant is not None
    history = (
        await session.execute(
            select(
                RiderOffer.rider_id,
                RiderOffer.created_at > db_now() - timedelta(seconds=REOFFER_COOLDOWN_SECONDS),
            ).where(RiderOffer.order_id == order_id)
        )
    ).all()
    tried_ever = {rider for rider, _ in history}
    tried_recently = {rider for rider, recent in history if recent}

    inner_km, max_km = settings.dispatch_radius_km, settings.dispatch_max_radius_km
    # One GEOSEARCH at the widest radius, nearest first: riders inside the inner radius
    # come first, so the inner radius is a distance threshold, not a second search.
    nearby = await locations.nearby_fresh(redis, restaurant.latitude, restaurant.longitude, max_km)
    spare = await spare_capacity(session, [c.rider_id for c in nearby])
    # Orders competing for the same riders: READY recently, unassigned, from restaurants
    # inside this search box. Old or far-away stuck orders must not trigger surge.
    dlat = max_km / 111.32
    dlng = max_km / (111.32 * max(math.cos(math.radians(restaurant.latitude)), 1e-6))
    waiting = await session.scalar(
        select(func.count())
        .select_from(Order)
        .join(Restaurant, Restaurant.id == Order.restaurant_id)
        .where(
            Order.status == OrderStatus.READY,
            Order.dispatch_status != DispatchStatus.ASSIGNED,
            Order.ready_at > db_now() - timedelta(minutes=SURGE_WINDOW_MINUTES),
            Restaurant.latitude.between(restaurant.latitude - dlat, restaurant.latitude + dlat),
            Restaurant.longitude.between(restaurant.longitude - dlng, restaurant.longitude + dlng),
        )
    )
    # Surge: more such orders than riders with a free slot nearby. Then search the whole
    # radius at once and offer the rider with the most free slots first, so riders already
    # carrying orders can finish them. Otherwise: nearest rider first.
    surge = (waiting or 0) > len(spare)
    if surge:
        nearby = sorted(nearby, key=lambda c: (-spare.get(c.rider_id, 0), c.distance_m))
        inner_km = max_km

    # Pass 1 skips everyone already tried; pass 2 (only when everyone nearby was tried)
    # re-offers riders whose earlier offer for this order is older than the cooldown.
    passes = [tried_ever] if tried_ever == tried_recently else [tried_ever, tried_recently]
    for exclude in passes:
        candidates = [c for c in nearby if c.rider_id in spare and c.rider_id not in exclude]
        for candidate in candidates:
            radius = inner_km if candidate.distance_m <= inner_km * 1000 else max_km
            # SKIP LOCKED: dispatch never *waits* for a rider row. Candidates come in a
            # different (distance) order for every order, so waiting could deadlock two
            # dispatches; a rider locked elsewhere is simply skipped this round.
            rider = await session.scalar(
                select(Rider)
                .where(Rider.id == candidate.rider_id)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
            # Re-check under the rider lock: concurrent dispatches of other orders may
            # have offered this rider work in the meantime.
            if (
                rider is None
                or rider.active_load + await _pending_offer_count(session, rider.id)
                >= rider.capacity
            ):
                continue
            offer = RiderOffer(
                id=uuid4(),
                order_id=order_id,
                rider_id=rider.id,
                status=OfferStatus.PENDING,
                distance_m=round(candidate.distance_m),
                radius_km=radius,
                expires_at=db_now() + timedelta(seconds=settings.offer_ttl_seconds),
            )
            session.add(offer)
            order.dispatch_status = DispatchStatus.OFFERED
            order.dispatch_attempts += 1
            session.add(
                _event(
                    order_id,
                    "dispatch.offered",
                    rider_id=rider.id,
                    offer_id=offer.id,
                    distance_m=offer.distance_m,
                    radius_km=radius,
                    surge=surge,
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()  # another worker created the pending offer first
                return DispatchOutcome("skipped", "offer_pending")
            return DispatchOutcome("offered", offer_id=offer.id, rider_id=rider.id, surge=surge)

    if order.dispatch_status != DispatchStatus.NO_RIDER:
        order.dispatch_status = DispatchStatus.NO_RIDER
        session.add(_event(order_id, "dispatch.no_rider", radius_km=max_km))
    await session.commit()
    return DispatchOutcome("no_rider", surge=surge)


# ---------- rider actions ----------


async def list_offers(
    session: AsyncSession, principal: Principal, rider_id: UUID
) -> list[RiderOffer]:
    ensure_self(principal, rider_id, allow_admin=True)
    result = await session.scalars(
        select(RiderOffer)
        .where(
            RiderOffer.rider_id == rider_id,
            RiderOffer.status == OfferStatus.PENDING,
            RiderOffer.expires_at > db_now(),
        )
        .order_by(RiderOffer.created_at)
    )
    return list(result)


async def _load_own_offer(
    session: AsyncSession, principal: Principal, rider_id: UUID, offer_id: UUID
) -> tuple[UUID, UUID]:
    ensure_self(principal, rider_id)
    row = (
        await session.execute(
            select(RiderOffer.order_id, RiderOffer.rider_id).where(RiderOffer.id == offer_id)
        )
    ).first()
    if row is None or row.rider_id != rider_id:
        raise OfferNotFound()
    return row.order_id, row.rider_id


def _not_pending(offer: RiderOffer) -> Conflict:
    if offer.status == OfferStatus.EXPIRED:
        return Conflict("This offer has expired.", code="OFFER_EXPIRED")
    return Conflict(
        f"This offer is no longer pending ({offer.status}).",
        code="OFFER_NOT_PENDING",
        details={"status": offer.status},
    )


async def accept_offer(
    session: AsyncSession, redis: Redis, principal: Principal, rider_id: UUID, offer_id: UUID
) -> Assignment:
    order_id, _ = await _load_own_offer(session, principal, rider_id, offer_id)
    # Checked before taking locks, so no row lock is held across a Redis round trip.
    if not await locations.is_online(redis, rider_id):
        raise Conflict(
            "Rider is offline; send a location ping before accepting.", code="RIDER_OFFLINE"
        )

    order = await _lock_order(session, order_id)
    rider = await session.scalar(
        select(Rider)
        .where(Rider.id == rider_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    offer = await session.scalar(
        select(RiderOffer)
        .where(RiderOffer.id == offer_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert order is not None and rider is not None and offer is not None

    if offer.status != OfferStatus.PENDING:
        raise _not_pending(offer)
    if order.status != OrderStatus.READY:
        offer.status = OfferStatus.CANCELLED
        await session.commit()
        raise Conflict(
            "Order is no longer available.",
            code="ORDER_NOT_AVAILABLE",
            details={"status": order.status},
        )
    if await active_assignment(session, order_id) is not None:
        raise Conflict("Order is already assigned to another rider.", code="ORDER_ALREADY_ASSIGNED")

    # The expiry check is part of the claim itself, evaluated by the database clock.
    claimed = await session.execute(
        update(RiderOffer)
        .where(
            RiderOffer.id == offer_id,
            RiderOffer.status == OfferStatus.PENDING,
            RiderOffer.expires_at > db_now(),
        )
        .values(status=OfferStatus.ACCEPTED, responded_at=db_now())
    )
    if claimed.rowcount != 1:  # type: ignore[attr-defined]
        # We hold the offer lock and it is PENDING, so the only reason is expiry: a late
        # accept. Settle it as EXPIRED now (the same row the expiry job would update) so the
        # order moves to the next rider immediately. Nothing is reserved.
        offer.status = OfferStatus.EXPIRED
        order.dispatch_status = DispatchStatus.SEARCHING
        session.add(
            _event(
                order_id,
                "dispatch.offer_expired",
                rider_id=rider_id,
                offer_id=offer_id,
                late_accept=True,
            )
        )
        await session.commit()
        await _enqueue_dispatch(order_id)
        raise Conflict("This offer has expired.", code="OFFER_EXPIRED")
    reserved = await session.execute(
        update(Rider)
        .where(Rider.id == rider_id, Rider.active_load < Rider.capacity)
        .values(active_load=Rider.active_load + 1)
    )
    if reserved.rowcount != 1:  # type: ignore[attr-defined]
        await session.rollback()
        raise Conflict("Rider is already at full capacity.", code="RIDER_AT_CAPACITY")

    assignment = Assignment(order_id=order_id, rider_id=rider_id, offer_id=offer_id)
    session.add(assignment)
    order.dispatch_status = DispatchStatus.ASSIGNED
    order.version += 1
    session.add(_event(order_id, "dispatch.assigned", rider_id=rider_id, offer_id=offer_id))
    add_outbox_event(
        session,
        aggregate_type="order",
        aggregate_id=order_id,
        event_type="order.rider_assigned",
        payload={"order_id": str(order_id), "rider_id": str(rider_id)},
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()  # unique active assignment: someone else won
        raise Conflict(
            "Order is already assigned to another rider.", code="ORDER_ALREADY_ASSIGNED"
        ) from exc
    # Register for tracking synchronously, so the very next ping is published even before the
    # outbox delivers rider_assigned (which then publishes the status event).
    restaurant = await session.get(Restaurant, order.restaurant_id)
    assert restaurant is not None
    await tracking_stream.cache_track(
        redis,
        order_id,
        status=order.status,
        restaurant=(restaurant.latitude, restaurant.longitude),
        drop=(order.delivery_lat, order.delivery_lng),
        rider_id=rider_id,
    )
    await queue.kick_outbox_async()
    logger.info(
        "offer_accepted",
        extra={"order_id": str(order_id), "rider_id": str(rider_id), "offer_id": str(offer_id)},
    )
    return assignment


async def decline_offer(
    session: AsyncSession, principal: Principal, rider_id: UUID, offer_id: UUID
) -> RiderOffer:
    order_id, _ = await _load_own_offer(session, principal, rider_id, offer_id)
    order = await _lock_order(session, order_id)
    offer = await session.scalar(
        select(RiderOffer)
        .where(RiderOffer.id == offer_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    assert order is not None and offer is not None
    if offer.status != OfferStatus.PENDING:
        raise _not_pending(offer)
    offer.status = OfferStatus.DECLINED
    offer.responded_at = db_now()
    if order.status == OrderStatus.READY:
        order.dispatch_status = DispatchStatus.SEARCHING
    session.add(_event(order_id, "dispatch.offer_declined", rider_id=rider_id, offer_id=offer_id))
    await session.commit()
    await _enqueue_dispatch(order_id)
    return offer


# ---------- expiry and retry (worker side) ----------


async def expire_offer(session: AsyncSession, offer_id: UUID) -> UUID | None:
    """PENDING -> EXPIRED if (and only if) still pending and past expiry. Returns the order id."""
    order_id = await session.scalar(select(RiderOffer.order_id).where(RiderOffer.id == offer_id))
    if order_id is None:
        return None
    order = await _lock_order(session, order_id)
    expired = await session.execute(
        update(RiderOffer)
        .where(
            RiderOffer.id == offer_id,
            RiderOffer.status == OfferStatus.PENDING,
            RiderOffer.expires_at <= db_now(),
        )
        .values(status=OfferStatus.EXPIRED)
        .returning(RiderOffer.rider_id)
    )
    rider_id = expired.scalar()
    if rider_id is None:
        await session.rollback()
        return None
    if order is not None and order.status == OrderStatus.READY:
        order.dispatch_status = DispatchStatus.SEARCHING
    session.add(_event(order_id, "dispatch.offer_expired", rider_id=rider_id, offer_id=offer_id))
    await session.commit()
    return order_id


async def due_offer_ids(session: AsyncSession, limit: int = 200) -> list[UUID]:
    result = await session.scalars(
        select(RiderOffer.id)
        .where(RiderOffer.status == OfferStatus.PENDING, RiderOffer.expires_at <= db_now())
        .order_by(RiderOffer.expires_at)
        .limit(limit)
    )
    return list(result)


async def orders_needing_dispatch(session: AsyncSession, limit: int = 100) -> list[UUID]:
    """READY orders with no live offer and no rider: lost jobs, no-rider retries, expiries."""
    has_pending = exists().where(
        RiderOffer.order_id == Order.id, RiderOffer.status == OfferStatus.PENDING
    )
    has_rider = exists().where(
        Assignment.order_id == Order.id, Assignment.status == AssignmentStatus.ACTIVE
    )
    result = await session.scalars(
        select(Order.id)
        .where(
            Order.status == OrderStatus.READY,
            ~has_pending,
            ~has_rider,
            Order.updated_at < db_now() - timedelta(seconds=RETRY_GRACE_SECONDS),
        )
        .order_by(Order.ready_at)
        .limit(limit)
    )
    return list(result)


# ---------- called by the order state machine (inside its transaction) ----------


async def cancel_pending_offers(session: AsyncSession, order_id: UUID) -> None:
    await session.execute(
        update(RiderOffer)
        .where(RiderOffer.order_id == order_id, RiderOffer.status == OfferStatus.PENDING)
        .values(status=OfferStatus.CANCELLED)
    )


async def close_assignment(
    session: AsyncSession, order_id: UUID, *, completed: bool
) -> UUID | None:
    """Close the active assignment and release one unit of rider capacity, exactly once.

    The conditional ACTIVE -> COMPLETED/CANCELLED update is the guard: a second call (or a
    concurrent one) updates zero rows and releases nothing. Caller holds the order lock.
    """
    current = await active_assignment(session, order_id)
    if current is None:
        return None
    await session.execute(select(Rider.id).where(Rider.id == current.rider_id).with_for_update())
    closed = await session.execute(
        update(Assignment)
        .where(Assignment.id == current.id, Assignment.status == AssignmentStatus.ACTIVE)
        .values(
            status=AssignmentStatus.COMPLETED if completed else AssignmentStatus.CANCELLED,
            completed_at=db_now(),
        )
    )
    if closed.rowcount != 1:  # type: ignore[attr-defined]
        return None
    released = await session.execute(
        update(Rider)
        .where(Rider.id == current.rider_id, Rider.active_load > 0)
        .values(active_load=Rider.active_load - 1)
    )
    if released.rowcount != 1:  # type: ignore[attr-defined]
        raise RuntimeError("rider active_load already zero while closing an assignment")
    return current.rider_id
