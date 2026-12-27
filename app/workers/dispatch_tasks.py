import logging
from uuid import UUID

from redis.exceptions import RedisError

from app.config import get_settings
from app.database import SessionLocal
from app.integrations.redis import get_redis
from app.modules.dispatch import service
from app.workers import queue
from app.workers.celery_app import celery_app, run_async

logger = logging.getLogger("app.workers.dispatch")
EXPIRY_SLACK_SECONDS = 0.5  # fire just after expiry; the DB clock check makes early runs no-ops


async def run_dispatch(order_id: UUID) -> service.DispatchOutcome:
    # Release the guard first: anything that happens from now on may queue a new attempt.
    try:
        await get_redis().delete(queue.dispatch_guard_key(order_id))
    except RedisError:
        logger.warning("dispatch_guard_release_failed", extra={"order_id": str(order_id)})
    async with SessionLocal() as session:
        outcome = await service.dispatch_order(session, get_redis(), order_id)
    if outcome.result == "offered" and outcome.offer_id is not None:
        queue.enqueue_expiry(
            outcome.offer_id, get_settings().offer_ttl_seconds + EXPIRY_SLACK_SECONDS
        )
    logger.info(
        "dispatch_attempt",
        extra={
            "order_id": str(order_id),
            "result": outcome.result,
            "reason": outcome.reason,
            "rider_id": str(outcome.rider_id) if outcome.rider_id else None,
            "offer_id": str(outcome.offer_id) if outcome.offer_id else None,
            "surge": outcome.surge,
        },
    )
    return outcome


async def run_expiry(offer_id: UUID) -> None:
    async with SessionLocal() as session:
        order_id = await service.expire_offer(session, offer_id)
    if order_id is not None:
        queue.enqueue_dispatch(order_id)


async def run_sweep() -> tuple[int, int]:
    """Safety net for lost or delayed jobs: expire due offers, re-dispatch stuck orders."""
    async with SessionLocal() as session:
        due = await service.due_offer_ids(session)
    for offer_id in due:
        await run_expiry(offer_id)
    async with SessionLocal() as session:
        stuck = await service.orders_needing_dispatch(session)
    for order_id in stuck:
        queue.enqueue_dispatch(order_id)
    return len(due), len(stuck)


@celery_app.task(
    name=queue.DISPATCH_ORDER,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=30,
    max_retries=5,
)
def dispatch_order(order_id: str) -> None:
    run_async(run_dispatch(UUID(order_id)))


@celery_app.task(
    name=queue.EXPIRE_OFFER,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=30,
    max_retries=5,
)
def expire_offer(offer_id: str) -> None:
    run_async(run_expiry(UUID(offer_id)))


@celery_app.task(name="app.workers.dispatch_tasks.dispatch_sweep")
def dispatch_sweep() -> None:
    expired, requeued = run_async(run_sweep())
    if expired or requeued:
        logger.info("dispatch_sweep", extra={"expired": expired, "requeued": requeued})
