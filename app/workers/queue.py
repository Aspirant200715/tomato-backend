"""Enqueue jobs by task name, so domain code never imports task modules (no import cycles).

send_task is a blocking broker call; async callers in the API use the *_async wrappers.
"""

import asyncio
import logging
from uuid import UUID

from redis import Redis
from redis.exceptions import RedisError

from app.config import get_settings
from app.workers.celery_app import celery_app

logger = logging.getLogger("app.queue")

DISPATCH_ORDER = "app.workers.dispatch_tasks.dispatch_order"
EXPIRE_OFFER = "app.workers.dispatch_tasks.expire_offer"
PUBLISH_OUTBOX = "app.workers.outbox_tasks.publish_outbox"
# A queued dispatch job holds this guard until it starts. If the job is lost, the guard
# expires and the sweep can enqueue a fresh one.
DISPATCH_GUARD_SECONDS = 30

_redis: Redis | None = None


def _guard_redis() -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_url(get_settings().redis_url, socket_timeout=2)
    return _redis


def dispatch_guard_key(order_id: UUID | str) -> str:
    return f"dispatch:queued:{order_id}"


def enqueue_dispatch(order_id: UUID) -> None:
    """At most one queued dispatch job per order: the READY event, retries and the sweep
    all collapse into it, so a slow worker cannot be buried under duplicates."""
    key = dispatch_guard_key(order_id)
    try:
        if not _guard_redis().set(key, 1, nx=True, ex=DISPATCH_GUARD_SECONDS):
            return
    except RedisError:
        logger.warning("dispatch_guard_unavailable", exc_info=True)  # duplicates are harmless
    try:
        celery_app.send_task(DISPATCH_ORDER, args=[str(order_id)])
    except Exception:
        _guard_redis().delete(key)
        raise


def enqueue_expiry(offer_id: UUID, countdown: float) -> None:
    celery_app.send_task(EXPIRE_OFFER, args=[str(offer_id)], countdown=countdown)


def kick_outbox() -> None:
    celery_app.send_task(PUBLISH_OUTBOX)


async def kick_outbox_async() -> None:
    """Best effort: the periodic publisher picks the event up anyway if this fails."""
    try:
        await asyncio.to_thread(kick_outbox)
    except Exception:
        logger.warning("outbox_kick_failed", exc_info=True)
