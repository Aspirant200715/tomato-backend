import time

from app.integrations.redis import get_redis
from app.workers.celery_app import celery_app, run_async

HEARTBEAT_KEY = "worker:heartbeat"


@celery_app.task(name="app.workers.tasks.heartbeat")
def heartbeat() -> None:
    """Scheduled by beat, executed by a worker: a fresh key proves both are alive."""

    async def _beat() -> None:
        await get_redis().set(HEARTBEAT_KEY, int(time.time()), ex=60)

    run_async(_beat())
