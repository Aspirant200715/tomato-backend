import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.outbox import OutboxEvent, publish_pending
from app.database import SessionLocal
from app.integrations.redis import get_redis
from app.modules.tracking import service as tracking
from app.workers import queue
from app.workers.celery_app import celery_app, run_async

logger = logging.getLogger("app.workers.outbox")


async def route_event(session: AsyncSession, event: OutboxEvent) -> None:
    """Turn committed domain events into jobs and tracking events.

    Runs only for committed changes, so customers never see a state that was rolled back.
    Unknown events are simply marked published.
    """
    if event.event_type == "order.status_changed" and event.payload.get("to") == "READY":
        queue.enqueue_dispatch(event.aggregate_id)
    if event.event_type in {"order.status_changed", "order.rider_assigned"}:
        await tracking.refresh_order(
            session, get_redis(), event.aggregate_id, event.payload.get("to")
        )


@celery_app.task(name=queue.PUBLISH_OUTBOX)
def publish_outbox() -> None:
    async def _publish() -> int:
        async with SessionLocal() as session:
            return await publish_pending(session, route_event)

    published = run_async(_publish())
    if published:
        logger.info("outbox_published", extra={"count": published})
