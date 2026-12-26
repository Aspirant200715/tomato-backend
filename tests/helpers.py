from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, select

from app.core.security import UNUSABLE_PASSWORD, Principal, Role, create_access_token
from app.database import SessionLocal
from app.modules.auth.models import User
from app.modules.orders.models import OrderEvent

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


async def count(model, *where) -> int:
    async with SessionLocal() as session:
        return await session.scalar(select(func.count()).select_from(model).where(*where)) or 0


async def status_events(order_id: str) -> list[tuple[str | None, str | None]]:
    async with SessionLocal() as session:
        rows = await session.execute(
            select(OrderEvent.from_status, OrderEvent.to_status)
            .where(
                OrderEvent.order_id == UUID(order_id),
                OrderEvent.event_type.in_(["order.created", "order.status_changed"]),
            )
            .order_by(OrderEvent.id)
        )
        return [tuple(r) for r in rows]


WEBHOOK_SECRET = "whsec_test_secret"


def webhook_request(
    event_id: str,
    order_id: str,
    amount: int,
    *,
    type_: str = "payment.succeeded",
    secret: str = WEBHOOK_SECRET,
    timestamp: int | None = None,
) -> tuple[bytes, dict[str, str]]:
    import json

    from app.modules.payments.signing import sign_header

    raw = json.dumps(
        {"id": event_id, "type": type_, "data": {"order_id": order_id, "amount": amount}}
    ).encode()
    return raw, {
        "X-Signature": sign_header(secret, raw, timestamp),
        "Content-Type": "application/json",
    }


async def pay(client, order: dict, event_id: str | None = None):
    raw, headers = webhook_request(event_id or f"evt_{uuid4().hex}", order["id"], order["total"])
    r = await client.post("/api/payments/webhook", content=raw, headers=headers)
    assert r.status_code == 200, r.text
    return r


async def ready_order(client, customer, restaurant, **overrides) -> dict:
    """Place, pay, accept and mark READY: the order is now waiting for dispatch."""
    order = await place_order(client, customer, restaurant, **overrides)
    await pay(client, order)
    headers = bearer(restaurant["token"])
    for status in ("ACCEPTED", "READY"):
        r = await client.post(
            f"/api/orders/{order['id']}/status", json={"status": status}, headers=headers
        )
        assert r.status_code == 200, r.text
    return order


async def ping(client, rider, lat, lng):
    r = await client.post(
        f"/api/riders/{rider['id']}/location",
        json={"lat": lat, "lng": lng},
        headers=bearer(rider["token"]),
    )
    assert r.status_code == 200, r.text
