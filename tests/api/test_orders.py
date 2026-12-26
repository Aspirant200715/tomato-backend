from uuid import uuid4

import pytest

from app.modules.orders.models import Order
from tests.helpers import bearer, count, make_actors, order_body, place_order


@pytest.fixture
async def actors(client):
    return await make_actors(client, restaurants=2, customers=2)


def _headers(actor, key=None):
    return {**bearer(actor["token"]), "Idempotency-Key": key or uuid4().hex}


async def test_create_order_contract(client, actors):
    customer, restaurant = actors["customers"][0], actors["restaurants"][0]
    r = await client.post(
        "/api/orders", json=order_body(restaurant["id"]), headers=_headers(customer)
    )
    assert r.status_code == 201
    body = r.json()
    assert {"id", "status", "total"} <= set(body)
    assert body["status"] == "PLACED"
    assert body["total"] == 24000  # 2 x 12000, computed by the server
    assert body["payment_status"] == "PENDING"


async def test_client_total_is_ignored_when_items_are_priced(client, actors):
    order = await place_order(client, actors["customers"][0], actors["restaurants"][0], total=1)
    assert order["total"] == 24000


async def test_lenient_aliases(client, actors):
    body = {
        "restaurantId": actors["restaurants"][0]["id"],
        "items": [{"item_name": "Idli", "qty": 3, "price": 4000}],
        "unknown_field": "ignored",
    }
    r = await client.post("/api/orders", json=body, headers=_headers(actors["customers"][0]))
    assert r.status_code == 201, r.text
    assert r.json()["total"] == 12000


async def test_total_only_body(client, actors):
    body = {"restaurant_id": actors["restaurants"][0]["id"], "total": 12345}
    r = await client.post("/api/orders", json=body, headers=_headers(actors["customers"][0]))
    assert r.status_code == 201
    assert r.json()["total"] == 12345


async def test_missing_jwt(client, actors):
    r = await client.post(
        "/api/orders",
        json=order_body(actors["restaurants"][0]["id"]),
        headers={"Idempotency-Key": "k"},
    )
    assert r.status_code == 401


async def test_wrong_role(client, actors):
    r = await client.post(
        "/api/orders",
        json=order_body(actors["restaurants"][0]["id"]),
        headers=_headers(actors["restaurants"][0]),
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "ROLE_FORBIDDEN"


@pytest.mark.parametrize("key", [None, "", "has space", "x" * 256])
async def test_missing_or_bad_idempotency_key(client, actors, key):
    headers = bearer(actors["customers"][0]["token"])
    if key is not None:
        headers["Idempotency-Key"] = key
    r = await client.post(
        "/api/orders", json=order_body(actors["restaurants"][0]["id"]), headers=headers
    )
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


async def test_unknown_restaurant(client, actors):
    r = await client.post(
        "/api/orders", json=order_body(str(uuid4())), headers=_headers(actors["customers"][0])
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "RESTAURANT_NOT_FOUND"


@pytest.mark.parametrize(
    "items",
    [
        [{"name": "x", "quantity": 0, "unit_price": 100}],
        [{"name": "x", "quantity": -1, "unit_price": 100}],
        [{"name": "x", "quantity": 1, "unit_price": -5}],
        [{"name": "x", "quantity": 1, "unit_price": 1.5}],
        [{"name": "x", "quantity": 1}],  # no price and no total
        [{"name": "a", "quantity": 1, "unit_price": 1}, {"name": "b", "quantity": 1}],
        [{"name": "x", "quantity": 1, "unit_price": 100}] * 51,
    ],
)
async def test_invalid_items(client, actors, items):
    body = {"restaurant_id": actors["restaurants"][0]["id"], "items": items}
    r = await client.post("/api/orders", json=body, headers=_headers(actors["customers"][0]))
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_invalid_delivery_coordinates(client, actors):
    body = order_body(actors["restaurants"][0]["id"], delivery={"lat": 91, "lng": 0})
    r = await client.post("/api/orders", json=body, headers=_headers(actors["customers"][0]))
    assert r.status_code == 422


async def test_same_key_same_payload_returns_original(client, actors):
    customer, restaurant = actors["customers"][0], actors["restaurants"][0]
    headers = _headers(customer, key="order-1")
    first = await client.post("/api/orders", json=order_body(restaurant["id"]), headers=headers)
    again = await client.post("/api/orders", json=order_body(restaurant["id"]), headers=headers)
    assert first.status_code == 201
    assert again.status_code == 200
    assert again.headers["idempotent-replayed"] == "true"
    assert again.json()["id"] == first.json()["id"]
    assert await count(Order) == 1


async def test_same_key_different_payload_conflicts(client, actors):
    customer, restaurant = actors["customers"][0], actors["restaurants"][0]
    headers = _headers(customer, key="order-1")
    await client.post("/api/orders", json=order_body(restaurant["id"]), headers=headers)
    r = await client.post(
        "/api/orders",
        json=order_body(restaurant["id"], items=[{"name": "Vada", "quantity": 1, "unit_price": 1}]),
        headers=headers,
    )
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert await count(Order) == 1


async def test_key_is_scoped_per_customer(client, actors):
    a, b = actors["customers"]
    restaurant = actors["restaurants"][0]
    r1 = await client.post(
        "/api/orders", json=order_body(restaurant["id"]), headers=_headers(a, "k")
    )
    r2 = await client.post(
        "/api/orders", json=order_body(restaurant["id"]), headers=_headers(b, "k")
    )
    assert r1.status_code == r2.status_code == 201
    assert r1.json()["id"] != r2.json()["id"]


async def test_order_visibility(client, actors):
    owner, other = actors["customers"]
    rest, other_rest = actors["restaurants"]
    order = await place_order(client, owner, rest)
    url = f"/api/orders/{order['id']}"

    assert (await client.get(url, headers=bearer(owner["token"]))).status_code == 200
    assert (await client.get(url, headers=bearer(rest["token"]))).status_code == 200
    for outsider in (other, other_rest):
        r = await client.get(url, headers=bearer(outsider["token"]))
        assert r.status_code == 404
        assert r.json()["error"]["code"] == "ORDER_NOT_FOUND"


async def test_unknown_and_malformed_order_ids(client, actors):
    headers = bearer(actors["customers"][0]["token"])
    assert (await client.get(f"/api/orders/{uuid4()}", headers=headers)).status_code == 404
    assert (await client.get("/api/orders/not-a-uuid", headers=headers)).status_code == 422
