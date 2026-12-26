import logging
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.orders.models import Order, OrderEvent
from app.modules.orders.service import OrderNotFound
from app.modules.orders.state_machine import OrderStatus, PaymentStatus
from app.modules.payments.models import EventOutcome, Payment, PaymentEvent, PaymentState

logger = logging.getLogger("app.payments")


class WebhookData(BaseModel):
    model_config = ConfigDict(extra="ignore")

    order_id: UUID
    amount: int = Field(ge=0)


class WebhookEvent(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str = Field(min_length=1, max_length=255)
    type: Literal["payment.succeeded", "payment.failed"]
    data: WebhookData


class WebhookResult(BaseModel):
    status: Literal["processed", "duplicate"]
    event_id: str
    outcome: EventOutcome | None = None


async def _already_processed(session: AsyncSession, event_id: str) -> bool:
    found = await session.scalar(
        select(PaymentEvent.id).where(PaymentEvent.provider_event_id == event_id)
    )
    return found is not None


def _decide(event: WebhookEvent, order: Order, payment: Payment) -> EventOutcome:
    if payment.status == PaymentState.SUCCEEDED:
        return EventOutcome.IGNORED_ALREADY_PAID  # a second success/failure changes nothing
    if event.type == "payment.failed":
        return EventOutcome.FAILED
    if order.status == OrderStatus.CANCELLED:
        return EventOutcome.REFUND_REQUIRED  # record the money, never resurrect the order
    return EventOutcome.APPLIED


async def process_event(
    session: AsyncSession, event: WebhookEvent, payload: dict[str, Any]
) -> WebhookResult:
    duplicate = WebhookResult(status="duplicate", event_id=event.id)
    if await _already_processed(session, event.id):
        return duplicate

    # Lock order then payment (the global lock order), so concurrent deliveries of the
    # same event serialise here and the second one sees the first one's row.
    order = await session.scalar(
        select(Order).where(Order.id == event.data.order_id).with_for_update()
    )
    if order is None:
        raise OrderNotFound(details={"order_id": str(event.data.order_id)})
    payment = await session.scalar(
        select(Payment).where(Payment.order_id == order.id).with_for_update()
    )
    assert payment is not None  # created with every order
    if await _already_processed(session, event.id):
        await session.rollback()
        return duplicate

    if event.data.amount != order.total:
        raise AppError(
            "Payment amount does not match the order total.",
            code="AMOUNT_MISMATCH",
            status_code=422,
            details={"expected": order.total, "received": event.data.amount},
        )

    outcome = _decide(event, order, payment)
    if outcome == EventOutcome.APPLIED:
        payment.status = PaymentState.SUCCEEDED
        payment.provider_reference = event.id
        order.payment_status = PaymentStatus.PAID
    elif outcome == EventOutcome.REFUND_REQUIRED:
        payment.status = PaymentState.SUCCEEDED
        payment.provider_reference = event.id
        order.payment_status = PaymentStatus.REFUND_REQUIRED
    elif outcome == EventOutcome.FAILED:
        payment.status = PaymentState.FAILED
        if order.status != OrderStatus.CANCELLED:
            order.payment_status = PaymentStatus.FAILED

    session.add(
        PaymentEvent(
            provider_event_id=event.id,
            order_id=order.id,
            event_type=event.type,
            amount=event.data.amount,
            outcome=outcome,
            payload=payload,
        )
    )
    session.add(
        OrderEvent(
            order_id=order.id,
            event_type=event.type,
            from_status=order.status,
            to_status=order.status,
            details={"provider_event_id": event.id, "outcome": outcome},
        )
    )
    try:
        await session.commit()
    except IntegrityError:
        # Belt and braces: the unique constraint is the final word on duplicates.
        await session.rollback()
        return duplicate
    logger.info(
        "payment_event_processed",
        extra={"order_id": str(order.id), "event_id": event.id, "outcome": outcome},
    )
    return WebhookResult(status="processed", event_id=event.id, outcome=outcome)
