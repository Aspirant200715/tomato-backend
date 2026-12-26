from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, Identity, Index, String, func, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base, CreatedAt


class OutboxEvent(CreatedAt, Base):
    """Written in the same transaction as the state change it describes, published later.

    This is what makes "commit + enqueue" safe: the event exists iff the change committed.
    """

    __tablename__ = "outbox_events"
    __table_args__ = (
        Index("ix_outbox_events_unpublished", "id", postgresql_where=text("published_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    aggregate_type: Mapped[str] = mapped_column(String(32))
    aggregate_id: Mapped[UUID]
    event_type: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")


def add_outbox_event(
    session: AsyncSession,
    *,
    aggregate_type: str,
    aggregate_id: UUID,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    session.add(
        OutboxEvent(
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            event_type=event_type,
            payload=payload,
        )
    )


async def publish_pending(
    session: AsyncSession,
    route: Callable[[AsyncSession, OutboxEvent], Awaitable[None]],
    limit: int = 100,
) -> int:
    """Claim unpublished events (SKIP LOCKED, so parallel publishers never double-claim),
    hand each to `route`, and mark them published in the same transaction.

    If routing or the commit fails, the rows stay unpublished and are retried: delivery is
    at-least-once, which is why every consumer is idempotent.
    """
    events = (
        await session.scalars(
            select(OutboxEvent)
            .where(OutboxEvent.published_at.is_(None))
            .order_by(OutboxEvent.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
    ).all()
    for event in events:
        event.attempts += 1
        await route(session, event)
        event.published_at = func.now()
    await session.commit()
    return len(events)
