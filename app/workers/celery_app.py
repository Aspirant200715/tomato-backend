import asyncio
from collections.abc import Coroutine
from typing import Any

from celery import Celery
from celery.signals import task_failure, worker_process_init

import app.models  # noqa: F401  (register every ORM mapper so foreign keys resolve in workers)
from app.config import get_settings
from app.core.logging import configure_logging

settings = get_settings()

celery_app = Celery(
    "tomato_live",
    broker=settings.celery_broker_url,
    include=["app.workers.tasks", "app.workers.outbox_tasks", "app.workers.dispatch_tasks"],
)
celery_app.conf.update(
    task_acks_late=True,  # a job is re-delivered if the worker dies mid-task
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_ignore_result=True,
    task_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    broker_connection_retry_on_startup=True,
    broker_transport_options={"visibility_timeout": 300},
    worker_hijack_root_logger=False,
    worker_redirect_stdouts=False,  # our JSON handler writes to stdout directly
    beat_schedule={
        "worker-heartbeat": {"task": "app.workers.tasks.heartbeat", "schedule": 10.0},
        "publish-outbox": {"task": "app.workers.outbox_tasks.publish_outbox", "schedule": 1.0},
        "dispatch-sweep": {"task": "app.workers.dispatch_tasks.dispatch_sweep", "schedule": 2.0},
        "cleanup-idempotency": {
            "task": "app.workers.tasks.cleanup_idempotency_records",
            "schedule": 3600.0,
        },
        "sweep-offline-riders": {
            "task": "app.workers.tasks.sweep_offline_riders",
            "schedule": 10.0,
        },
    },
)

_loop: asyncio.AbstractEventLoop | None = None


@worker_process_init.connect
def _init_process(**_: Any) -> None:
    configure_logging(settings.log_level)
    # Engine is created at import time in the parent; drop any inherited pool state after fork.
    from app.database import engine

    engine.sync_engine.dispose(close=False)


@task_failure.connect
def _count_failure(**_: Any) -> None:
    from app.core import metrics

    run_async(metrics.incr(metrics.WORKER_FAILURES))


def run_async[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine on this worker process's persistent loop (keeps the DB pool reusable)."""
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)
    return _loop.run_until_complete(coro)
