import pytest

from app.workers import queue


@pytest.fixture(autouse=True)
def queued(monkeypatch):
    """Record jobs instead of sending them to the broker; tests run workers explicitly."""
    jobs: list[tuple[str, str]] = []
    monkeypatch.setattr(
        queue, "enqueue_dispatch", lambda order_id: jobs.append(("dispatch", str(order_id)))
    )
    monkeypatch.setattr(
        queue, "enqueue_expiry", lambda offer_id, countdown: jobs.append(("expire", str(offer_id)))
    )
    monkeypatch.setattr(queue, "kick_outbox", lambda: jobs.append(("outbox", "")))
    return jobs
