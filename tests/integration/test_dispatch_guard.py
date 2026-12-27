from uuid import uuid4

import pytest

from app.workers import dispatch_tasks, outbox_tasks, queue

# Bound before the autouse fixture replaces them with recorders.
from app.workers.queue import enqueue_dispatch as real_enqueue_dispatch
from app.workers.queue import kick_outbox as real_kick_outbox


def test_duplicate_triggers_collapse_into_one_queued_job(monkeypatch):
    sent: list[list[str]] = []
    monkeypatch.setattr(queue.celery_app, "send_task", lambda name, args=None: sent.append(args))
    order_id = uuid4()
    for _ in range(5):  # READY event, sweep passes, retries
        real_enqueue_dispatch(order_id)
    assert sent == [[str(order_id)]]
    real_enqueue_dispatch(uuid4())
    assert len(sent) == 2  # the guard is per order


async def test_job_start_releases_the_guard(monkeypatch):
    sent: list[list[str]] = []
    monkeypatch.setattr(queue.celery_app, "send_task", lambda name, args=None: sent.append(args))
    order_id = uuid4()
    real_enqueue_dispatch(order_id)
    await dispatch_tasks.run_dispatch(order_id)  # unknown order: skipped, but guard released
    real_enqueue_dispatch(order_id)
    assert len(sent) == 2


def test_failed_send_does_not_leave_the_guard_behind(monkeypatch):
    def broken(name, args=None):
        raise ConnectionError("broker down")

    monkeypatch.setattr(queue.celery_app, "send_task", broken)
    order_id = uuid4()
    with pytest.raises(ConnectionError):
        real_enqueue_dispatch(order_id)
    sent: list[list[str]] = []
    monkeypatch.setattr(queue.celery_app, "send_task", lambda name, args=None: sent.append(args))
    real_enqueue_dispatch(order_id)
    assert sent == [[str(order_id)]]


async def test_outbox_kicks_collapse_until_the_publisher_starts(monkeypatch):
    sent: list[list[str] | None] = []
    monkeypatch.setattr(queue.celery_app, "send_task", lambda name, args=None: sent.append(args))
    for _ in range(10):  # ten commits in a burst
        real_kick_outbox()
    assert len(sent) == 1
    await outbox_tasks.run_publish()  # starting the pass releases the guard
    real_kick_outbox()
    assert len(sent) == 2
