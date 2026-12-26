from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select, update

from app.core.security import UNUSABLE_PASSWORD, Principal, Role, create_access_token
from app.database import SessionLocal
from app.modules.auth.models import User
from app.modules.orders.models import Order, OrderEvent
from app.modules.orders.state_machine import PaymentStatus

NEAR = {"lat": 12.9716, "lng": 77.5946}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def make_actors(
    client, *, riders=0, restaurants=1, customers=1, capacity=2
) -> dict[str, Any]:
    r = await client.post(
        "/api/eval/actors",
        json={
            "riders": riders,
            "restaurants": restaurants,
            "customers": customers,
            "near": NEAR,
            "rider_capacity": capacity,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


async def admin_token() -> str:
    async with SessionLocal() as session:
        user = User(
            email=f"admin-{uuid4().hex[:8]}@test.local",
            password_hash=UNUSABLE_PASSWORD,
            role=Role.ADMIN,
            name="Admin",
        )
        session.add(user)
        await session.commit()
        return create_access_token(Principal(user_id=user.id, role=Role.ADMIN, actor_id=user.id))


def order_body(restaurant_id: str, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "restaurant_id": restaurant_id,
        "items": [{"name": "Masala Dosa", "quantity": 2, "unit_price": 12000}],
        "delivery": {"lat": 12.98, "lng": 77.60},
    }
    body.update(overrides)
    return body


async def place_order(client, customer, restaurant, key: str | None = None, **overrides) -> dict:
    r = await client.post(
        "/api/orders",
        json=order_body(restaurant["id"], **overrides),
        headers={**bearer(customer["token"]), "Idempotency-Key": key or uuid4().hex},
    )
    assert r.status_code == 201, r.text
    return r.json()


async def mark_paid(order_id: str) -> None:
    # Direct DB write until the webhook exists; webhook tests cover the real path.
    async with SessionLocal() as session:
        await session.execute(
            update(Order)
            .where(Order.id == UUID(order_id))
            .values(payment_status=PaymentStatus.PAID)
        )
        await session.commit()


async def count(model, *where) -> int:
    async with SessionLocal() as session:
        return await session.scalar(select(func.count()).select_from(model).where(*where)) or 0


async def status_events(order_id: str) -> list[tuple[str | None, str | None]]:
    async with SessionLocal() as session:
        rows = await session.execute(
            select(OrderEvent.from_status, OrderEvent.to_status)
            .where(OrderEvent.order_id == UUID(order_id))
            .order_by(OrderEvent.id)
        )
        return [tuple(r) for r in rows]
