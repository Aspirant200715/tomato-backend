from datetime import UTC, datetime
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import Forbidden, NotFound
from app.core.security import Principal, Role
from app.modules.dispatch.models import OfferStatus, RiderOffer
from app.modules.riders import locations
from app.modules.riders.locations import Candidate
from app.modules.riders.models import Rider, RiderStatus
from app.modules.riders.schemas import LocationAck, LocationPing
from app.modules.tracking import stream as tracking_stream


class RiderNotFound(NotFound):
    code = "RIDER_NOT_FOUND"
    message = "Rider was not found."


def ensure_self(principal: Principal, rider_id: UUID, *, allow_admin: bool = False) -> None:
    """Riders act only on their own id; admins only where explicitly allowed (read paths)."""
    if allow_admin and principal.role == Role.ADMIN:
        return
    if principal.role != Role.RIDER or principal.actor_id != rider_id:
        raise Forbidden("You can only act as your own rider.", code="RIDER_MISMATCH")


async def ingest_ping(
    session: AsyncSession, redis: Redis, principal: Principal, rider_id: UUID, ping: LocationPing
) -> LocationAck:
    ensure_self(principal, rider_id)
    result = await locations.record_ping(redis, rider_id, ping.lat, ping.lng)
    await tracking_stream.on_rider_ping(redis, rider_id, ping.lat, ping.lng, result.observed_at)
    if result.came_online:
        # Rare path (first ping after silence): mirror status to Postgres for ops visibility.
        updated = await session.execute(
            update(Rider).where(Rider.id == rider_id).values(status=RiderStatus.ONLINE)
        )
        if updated.rowcount == 0:  # type: ignore[attr-defined]
            raise RiderNotFound()
        await session.commit()
    return LocationAck(
        rider_id=rider_id,
        lat=ping.lat,
        lng=ping.lng,
        observed_at=datetime.fromtimestamp(result.observed_at, UTC),
    )


async def eligible_candidates(
    session: AsyncSession,
    candidates: list[Candidate],
    exclude: set[UUID] | frozenset[UUID] = frozenset(),
) -> list[Candidate]:
    """Filter fresh nearby riders to those with spare capacity, keeping nearest-first order.

    This is a pre-filter for choosing whom to offer; the accept transaction re-checks
    capacity with a conditional update, so a stale read here can never overbook a rider.
    """
    ids = [c.rider_id for c in candidates if c.rider_id not in exclude]
    if not ids:
        return []
    pending = (
        select(func.count())
        .where(RiderOffer.rider_id == Rider.id, RiderOffer.status == OfferStatus.PENDING)
        .correlate(Rider)
        .scalar_subquery()
    )
    # Pending offers count against capacity so a rider is never offered more than they can take.
    rows = await session.execute(
        select(Rider.id).where(Rider.id.in_(ids), Rider.active_load + pending < Rider.capacity)
    )
    spare = {r for (r,) in rows}
    return [c for c in candidates if c.rider_id in spare]


async def mark_stale_offline(session: AsyncSession, redis: Redis) -> int:
    stale = await locations.evict_stale(redis)
    if not stale:
        return 0
    result = await session.execute(
        update(Rider)
        .where(Rider.id.in_(stale), Rider.status == RiderStatus.ONLINE)
        .values(status=RiderStatus.OFFLINE)
    )
    await session.commit()
    return int(result.rowcount)  # type: ignore[attr-defined]
