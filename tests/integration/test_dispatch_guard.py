from uuid import uuid4

import pytest

from app.workers import dispatch_tasks, queue
from app.workers.queue import enqueue_dispatch as real_enqueue_dispatch  # before the autouse patch


def test_duplicate_triggers_collapse_into_one_queued_job(monkeypatch):
    sent: list[list[str]] = []
    monkeypatch.setattr(queue.celery_app, "send_task", lambda name, args: sent.append(args))
    order_id = uuid4()
    for _ in range(5):  # READY event, sweep passes, retries
        real_enqueue_dispatch(order_id)
    assert sent == [[str(order_id)]]
    real_enqueue_dispatch(uuid4())
    assert len(sent) == 2  # the guard is per order


async def test_job_start_releases_the_guard(monkeypatch):
    sent: list[list[str]] = []
    monkeypatch.setattr(queue.celery_app, "send_task", lambda name, args: sent.append(args))
    order_id = uuid4()
    real_enqueue_dispatch(order_id)
    await dispatch_tasks.run_dispatch(order_id)  # unknown order: skipped, but guard released
    real_enqueue_dispatch(order_id)
    assert len(sent) == 2


def test_failed_send_does_not_leave_the_guard_behind(monkeypatch):
    def broken(name, args):
        raise ConnectionError("broker down")

    monkeypatch.setattr(queue.celery_app, "send_task", broken)
    order_id = uuid4()
    with pytest.raises(ConnectionError):
        real_enqueue_dispatch(order_id)
    sent: list[list[str]] = []
    monkeypatch.setattr(queue.celery_app, "send_task", lambda name, args: sent.append(args))
    real_enqueue_dispatch(order_id)
    assert sent == [[str(order_id)]]
