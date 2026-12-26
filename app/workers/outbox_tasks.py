import logging

from app.core.outbox import OutboxEvent, publish_pending
from app.database import SessionLocal
from app.workers import queue
from app.workers.celery_app import celery_app, run_async

logger = logging.getLogger("app.workers.outbox")


def route_event(event: OutboxEvent) -> None:
    """Turn committed domain events into jobs. Unknown events are simply marked published."""
    if event.event_type == "order.status_changed" and event.payload.get("to") == "READY":
        queue.enqueue_dispatch(event.aggregate_id)


@celery_app.task(name=queue.PUBLISH_OUTBOX)
def publish_outbox() -> None:
    async def _publish() -> int:
        async with SessionLocal() as session:
            return await publish_pending(session, route_event)

    published = run_async(_publish())
    if published:
        logger.info("outbox_published", extra={"count": published})
