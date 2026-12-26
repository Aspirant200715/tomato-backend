"""Enqueue jobs by task name, so domain code never imports task modules (no import cycles).

send_task is a blocking broker call; async callers in the API use the *_async wrappers.
"""

import asyncio
import logging
from uuid import UUID

from app.workers.celery_app import celery_app

logger = logging.getLogger("app.queue")

DISPATCH_ORDER = "app.workers.dispatch_tasks.dispatch_order"
EXPIRE_OFFER = "app.workers.dispatch_tasks.expire_offer"
PUBLISH_OUTBOX = "app.workers.outbox_tasks.publish_outbox"


def enqueue_dispatch(order_id: UUID) -> None:
    celery_app.send_task(DISPATCH_ORDER, args=[str(order_id)])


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
