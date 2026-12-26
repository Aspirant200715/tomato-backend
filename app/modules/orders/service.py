import hashlib
import json
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, Conflict, Forbidden, NotFound
from app.core.outbox import add_outbox_event
from app.core.security import Principal, Role
from app.modules.dispatch import service as dispatch
from app.modules.orders.models import IdempotencyRecord, Order, OrderEvent, OrderItem
from app.modules.orders.schemas import GeoPoint, OrderCreate, OrderItemOut, OrderOut
from app.modules.orders.state_machine import (
    DispatchStatus,
    OrderStatus,
    PaymentStatus,
    check_transition,
)
from app.modules.payments.models import Payment
from app.modules.restaurants.models import Restaurant
from app.workers import queue

# Default drop-off when the client sends none: ~1.1 km north of the restaurant.
DEFAULT_DROP_OFFSET_DEG = 0.01


class OrderNotFound(NotFound):
    code = "ORDER_NOT_FOUND"
    message = "Order was not found."


def to_out(order: Order) -> OrderOut:
    return OrderOut(
        id=order.id,
        status=OrderStatus(order.status),
        total=order.total,
        payment_status=order.payment_status,
        dispatch_status=order.dispatch_status,
        customer_id=order.customer_id,
        restaurant_id=order.restaurant_id,
        items=[
            OrderItemOut(name=i.item_name, quantity=i.quantity, unit_price=i.unit_price)
            for i in order.items
        ],
        delivery=GeoPoint(lat=order.delivery_lat, lng=order.delivery_lng),
        version=order.version,
        created_at=order.created_at,
        updated_at=order.updated_at,
    )


def request_hash(body: OrderCreate) -> str:
    # Hash the validated model, so spelling variants of the same request hash identically.
    canonical = json.dumps(body.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


async def _replay(
    session: AsyncSession, customer_id: UUID, key: str, body_hash: str
) -> Order | None:
    record = await session.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.customer_id == customer_id,
            IdempotencyRecord.idempotency_key == key,
        )
    )
    if record is None:
        return None
    if record.request_hash != body_hash:
        raise Conflict(
            "This Idempotency-Key was already used with a different request body.",
            code="IDEMPOTENCY_KEY_REUSED",
        )
    order = await session.get(Order, record.order_id)
    assert order is not None  # FK guarantees it
    return order


async def create_order(
    session: AsyncSession, principal: Principal, body: OrderCreate, idempotency_key: str
) -> tuple[Order, bool]:
    """Returns (order, created). created=False means an idempotent replay."""
    body_hash = request_hash(body)
    if (
        existing := await _replay(session, principal.user_id, idempotency_key, body_hash)
    ) is not None:
        return existing, False

    restaurant = await session.get(Restaurant, body.restaurant_id)
    if restaurant is None:
        raise AppError(
            "Restaurant does not exist.",
            code="RESTAURANT_NOT_FOUND",
            status_code=422,
            details={"restaurant_id": str(body.restaurant_id)},
        )

    total = body.computed_total()
    drop = body.delivery or GeoPoint(
        lat=min(restaurant.latitude + DEFAULT_DROP_OFFSET_DEG, 90.0), lng=restaurant.longitude
    )
    order = Order(
        customer_id=principal.user_id,
        restaurant_id=restaurant.id,
        total=total,
        delivery_lat=drop.lat,
        delivery_lng=drop.lng,
        status=OrderStatus.PLACED,
        payment_status=PaymentStatus.PENDING,
        dispatch_status=DispatchStatus.NOT_STARTED,
    )
    if body.items and body.items[0].unit_price is not None:
        order.items = [
            OrderItem(
                position=n, item_name=i.name, quantity=i.quantity, unit_price=i.unit_price or 0
            )
            for n, i in enumerate(body.items)
        ]
    else:
        # Client sent only a total: keep one priced line so items always sum to the total.
        order.items = [OrderItem(position=0, item_name="Order", quantity=1, unit_price=total)]
    session.add(order)
    await session.flush()
    session.add(Payment(order_id=order.id, amount=total))
    session.add(
        IdempotencyRecord(
            customer_id=principal.user_id,
            idempotency_key=idempotency_key,
            request_hash=body_hash,
            order_id=order.id,
        )
    )
    session.add(
        OrderEvent(
            order_id=order.id,
            event_type="order.created",
            to_status=OrderStatus.PLACED,
            actor_id=principal.user_id,
            actor_role=principal.role,
            details={"total": total},
        )
    )
    try:
        await session.commit()
    except IntegrityError:
        # Lost the race on (customer_id, idempotency_key): return the winner's order.
        await session.rollback()
        winner = await _replay(session, principal.user_id, idempotency_key, body_hash)
        if winner is None:
            raise
        return winner, False
    return order, True


async def _relation(session: AsyncSession, order: Order, principal: Principal) -> bool:
    """Whether the caller may see this order at all (otherwise it is reported as missing)."""
    match principal.role:
        case Role.ADMIN:
            return True
        case Role.CUSTOMER:
            return order.customer_id == principal.user_id
        case Role.RESTAURANT:
            return order.restaurant_id == principal.actor_id
        case Role.RIDER:
            return await dispatch.rider_is_related(session, order.id, principal.actor_id)
    return False


async def get_visible_order(
    session: AsyncSession, order_id: UUID, principal: Principal, *, for_update: bool = False
) -> Order:
    stmt = select(Order).where(Order.id == order_id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    order = await session.scalar(stmt)
    # Hide existence from unrelated callers: 404, not 403.
    if order is None or not await _relation(session, order, principal):
        raise OrderNotFound()
    return order


async def transition_order(
    session: AsyncSession,
    order_id: UUID,
    target: OrderStatus,
    principal: Principal,
    reason: str | None = None,
) -> Order:
    # Row lock serialises concurrent transitions on the same order; the loser re-reads
    # the committed status and is validated against it.
    order = await get_visible_order(session, order_id, principal, for_update=True)
    current = OrderStatus(order.status)

    if current == target:
        await session.commit()  # releases the lock; nothing changed
        return order  # repeated request: idempotent no-op, no duplicate events

    check_transition(current, target, principal.role)

    if target in (OrderStatus.PICKED_UP, OrderStatus.DELIVERED):
        assignment = await dispatch.active_assignment(session, order.id)
        if assignment is None:
            raise Conflict("No rider is assigned to this order yet.", code="NO_RIDER_ASSIGNED")
        if principal.role == Role.RIDER and assignment.rider_id != principal.actor_id:
            raise Forbidden("Only the assigned rider can do this.", code="NOT_ASSIGNED_RIDER")

    if target == OrderStatus.ACCEPTED and order.payment_status != PaymentStatus.PAID:
        raise Conflict(
            "Order cannot be accepted until payment has succeeded.",
            code="PAYMENT_REQUIRED",
            details={"payment_status": order.payment_status},
        )

    order.status = target
    order.version += 1
    if target == OrderStatus.READY:
        order.dispatch_status = DispatchStatus.SEARCHING
        order.ready_at = func.now()
    elif target == OrderStatus.DELIVERED:
        order.dispatch_status = DispatchStatus.CLOSED
        await dispatch.close_assignment(session, order.id, completed=True)
    elif target == OrderStatus.CANCELLED:
        order.dispatch_status = DispatchStatus.CLOSED
        await dispatch.cancel_pending_offers(session, order.id)
        await dispatch.close_assignment(session, order.id, completed=False)
        if order.payment_status == PaymentStatus.PAID:
            order.payment_status = PaymentStatus.REFUND_REQUIRED

    session.add(
        OrderEvent(
            order_id=order.id,
            event_type="order.status_changed",
            from_status=current,
            to_status=target,
            actor_id=principal.user_id,
            actor_role=principal.role,
            details={"reason": reason} if reason else {},
        )
    )
    add_outbox_event(
        session,
        aggregate_type="order",
        aggregate_id=order.id,
        event_type="order.status_changed",
        payload={"order_id": str(order.id), "from": current, "to": target},
    )
    await session.commit()
    # Publish now (dispatch for READY, tracking events for every change), not on the next poll.
    await queue.kick_outbox_async()
    return order
