import logging
import time
from datetime import timedelta

from sqlalchemy import delete, func

from app.database import SessionLocal
from app.integrations.redis import get_redis
from app.modules.orders.models import IdempotencyRecord
from app.modules.riders import locations
from app.modules.riders.service import mark_stale_offline
from app.workers.celery_app import celery_app, run_async

logger = logging.getLogger("app.workers")
HEARTBEAT_KEY = "worker:heartbeat"


@celery_app.task(name="app.workers.tasks.heartbeat")
def heartbeat() -> None:
    """Scheduled by beat, executed by a worker: a fresh key proves both are alive."""

    async def _beat() -> None:
        await get_redis().set(HEARTBEAT_KEY, int(time.time()), ex=60)

    run_async(_beat())


@celery_app.task(name="app.workers.tasks.sweep_offline_riders")
def sweep_offline_riders() -> None:
    """Mirror Redis freshness into riders.status and forget long-silent positions. Idempotent."""

    async def _sweep() -> tuple[int, int]:
        redis = get_redis()
        async with SessionLocal() as session:
            marked = await mark_stale_offline(session, redis)
        purged = await locations.purge_expired_positions(redis)
        return marked, purged

    marked, purged = run_async(_sweep())
    if marked or purged:
        logger.info("offline_sweep", extra={"marked_offline": marked, "purged": purged})


IDEMPOTENCY_RETENTION = timedelta(hours=24)


@celery_app.task(name="app.workers.tasks.cleanup_idempotency_records")
def cleanup_idempotency_records() -> None:
    """Keys older than the retention window may be reused; the orders themselves are kept."""

    async def _cleanup() -> int:
        async with SessionLocal() as session:
            result = await session.execute(
                delete(IdempotencyRecord).where(
                    IdempotencyRecord.created_at < func.now() - IDEMPOTENCY_RETENTION
                )
            )
            await session.commit()
            return int(result.rowcount)  # type: ignore[attr-defined]

    deleted = run_async(_cleanup())
    if deleted:
        logger.info("idempotency_cleanup", extra={"deleted": deleted})
