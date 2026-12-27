"""Admin-only operational view: dispatch health, invariants and runtime counters."""

import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from redis.asyncio import Redis
from sqlalchemy import text

from app.config import get_settings
from app.core import metrics
from app.core.security import Role
from app.dependencies import Session, require_roles
from app.integrations.redis import get_redis
from app.modules.riders import locations

router = APIRouter(prefix="/api/admin", tags=["ops"])

_COUNTS = text(
    """
    SELECT 'order:' || status, count(*) FROM orders
      WHERE created_at > now() - make_interval(mins => :minutes) GROUP BY 1
    UNION ALL
    SELECT 'dispatch:' || dispatch_status, count(*) FROM orders
      WHERE created_at > now() - make_interval(mins => :minutes) GROUP BY 1
    UNION ALL
    SELECT 'offer:' || status, count(*) FROM rider_offers
      WHERE created_at > now() - make_interval(mins => :minutes) GROUP BY 1
    UNION ALL
    SELECT 'payment_event:' || outcome, count(*) FROM payment_events
      WHERE processed_at > now() - make_interval(mins => :minutes) GROUP BY 1
    """
)

# Seconds from READY to the first offer, and from READY to the accepted assignment.
_LATENCY = text(
    """
    WITH ready AS (
      SELECT id, ready_at FROM orders
      WHERE ready_at IS NOT NULL AND ready_at > now() - make_interval(mins => :minutes)
    ), first_offer AS (
      SELECT r.id, extract(epoch FROM min(o.created_at) - r.ready_at) AS s
      FROM ready r JOIN rider_offers o ON o.order_id = r.id GROUP BY r.id, r.ready_at
    ), assigned AS (
      SELECT extract(epoch FROM a.assigned_at - r.ready_at) AS s
      FROM ready r JOIN assignments a ON a.order_id = r.id
    )
    SELECT 'ready_to_first_offer' AS name, count(*) AS n,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY s) AS p50,
           percentile_cont(0.95) WITHIN GROUP (ORDER BY s) AS p95,
           max(s) AS max FROM first_offer
    UNION ALL
    SELECT 'ready_to_assigned', count(*),
           percentile_cont(0.5) WITHIN GROUP (ORDER BY s),
           percentile_cont(0.95) WITHIN GROUP (ORDER BY s), max(s) FROM assigned
    """
)

# Every value must be 0. These read the whole tables, not the window: a violation is never old.
_INVARIANTS = text(
    """
    SELECT
      (SELECT count(*) FROM (SELECT order_id FROM assignments
         GROUP BY order_id HAVING count(*) > 1) x) AS orders_assigned_more_than_once,
      (SELECT count(*) FROM (SELECT order_id FROM rider_offers WHERE status = 'ACCEPTED'
         GROUP BY order_id HAVING count(*) > 1) x) AS orders_with_two_accepted_offers,
      (SELECT count(*) FROM riders WHERE active_load > capacity) AS riders_over_capacity,
      (SELECT count(*) FROM riders r WHERE r.active_load <> (
         SELECT count(*) FROM assignments a
         WHERE a.rider_id = r.id AND a.status = 'ACTIVE')) AS riders_load_mismatch,
      (SELECT count(*) FROM orders o WHERE o.status IN ('PICKED_UP', 'DELIVERED')
         AND NOT EXISTS (SELECT 1 FROM assignments a WHERE a.order_id = o.id))
         AS picked_up_without_assignment
    """
)

_BACKLOG = text(
    """
    SELECT
      (SELECT count(*) FROM outbox_events WHERE published_at IS NULL) AS outbox_unpublished,
      (SELECT count(*) FROM rider_offers
         WHERE status = 'PENDING' AND expires_at < now() - interval '5 seconds')
         AS offers_overdue_expiry,
      (SELECT count(*) FROM riders WHERE status = 'ONLINE') AS riders_online_db
    """
)


async def _queue_depth() -> int | None:
    """Jobs waiting in the Celery broker (default queue)."""
    broker = Redis.from_url(get_settings().celery_broker_url, socket_timeout=2)
    try:
        return int(await broker.llen("celery"))
    except Exception:
        return None
    finally:
        await broker.aclose()


def _round(value: Any) -> float | None:
    return None if value is None else round(float(value), 3)


@router.get("/metrics", dependencies=[Depends(require_roles(Role.ADMIN))])
async def ops_metrics(
    session: Session,
    window_minutes: Annotated[int, Query(ge=1, le=1440)] = 60,
) -> dict[str, Any]:
    """Counts and latencies over the last `window_minutes`; invariants over all data.

    Every value under `invariants` must be 0.
    """
    window = {"minutes": window_minutes}
    counts = {k: int(v) for k, v in (await session.execute(_COUNTS, window)).all()}
    latency = {
        row.name: {
            "count": int(row.n),
            **{k: _round(getattr(row, k)) for k in ("p50", "p95", "max")},
        }
        for row in (await session.execute(_LATENCY, window)).all()
    }
    invariants = dict((await session.execute(_INVARIANTS)).one()._mapping)
    backlog = dict((await session.execute(_BACKLOG)).one()._mapping)

    redis = get_redis()
    cutoff = time.time() - get_settings().rider_offline_seconds
    fresh = await redis.zcount(locations.LAST_SEEN_KEY, cutoff, "+inf")
    silent = await redis.zcount(locations.LAST_SEEN_KEY, "-inf", f"({cutoff}")
    return {
        "window_minutes": window_minutes,
        "invariants": invariants,
        "dispatch_latency_seconds": latency,
        "counts": counts,
        "riders": {
            "fresh_location": fresh,
            "silent_recently": silent,
            "online_in_db": backlog.pop("riders_online_db"),
        },
        "backlog": {**backlog, "celery_queue_depth": await _queue_depth()},
        "counters": await metrics.snapshot(),
    }
