import asyncio
import json
import time

import pytest
from sqlalchemy import select

from app.database import SessionLocal
from app.modules.payments.models import Payment, PaymentEvent
from tests.helpers import (
    bearer,
    count,
    make_actors,
    pay,
    place_order,
    webhook_request,
)

URL = "/api/payments/webhook"


@pytest.fixture
async def ctx(client):
    actors = await make_actors(client, restaurants=1, customers=1)
    order = await place_order(client, actors["customers"][0], actors["restaurants"][0])
    return {"order": order, **actors}


async def _order(client, ctx):
    r = await client.get(
        f"/api/orders/{ctx['order']['id']}", headers=bearer(ctx["customers"][0]["token"])
    )
    return r.json()


async def test_valid_webhook_marks_order_paid(client, ctx):
    r = await pay(client, ctx["order"], "evt_ok")
    assert r.json() == {"status": "processed", "event_id": "evt_ok", "outcome": "APPLIED"}
    assert (await _order(client, ctx))["payment_status"] == "PAID"
    async with SessionLocal() as s:
        payment = await s.scalar(select(Payment))
    assert payment.status == "SUCCEEDED" and payment.provider_reference == "evt_ok"


async def test_restaurant_can_accept_only_after_payment(client, ctx):
    url = f"/api/orders/{ctx['order']['id']}/status"
    headers = bearer(ctx["restaurants"][0]["token"])
    assert (await client.post(url, json={"status": "ACCEPTED"}, headers=headers)).status_code == 409
    await pay(client, ctx["order"])
    assert (await client.post(url, json={"status": "ACCEPTED"}, headers=headers)).status_code == 200


async def test_missing_signature(client, ctx):
    raw, _ = webhook_request("evt", ctx["order"]["id"], ctx["order"]["total"])
    r = await client.post(URL, content=raw, headers={"Content-Type": "application/json"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "SIGNATURE_MISSING"


async def test_forged_signature(client, ctx):
    raw, headers = webhook_request("evt", ctx["order"]["id"], ctx["order"]["total"], secret="guess")
    r = await client.post(URL, content=raw, headers=headers)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "SIGNATURE_INVALID"
    assert (await _order(client, ctx))["payment_status"] == "PENDING"


async def test_tampered_body(client, ctx):
    raw, headers = webhook_request("evt", ctx["order"]["id"], ctx["order"]["total"])
    tampered = raw.replace(b'"amount": ', b'"amount": 1')
    r = await client.post(URL, content=tampered, headers=headers)
    assert r.status_code == 401


async def test_stale_timestamp_replay_rejected(client, ctx):
    old = int(time.time()) - 3600
    raw, headers = webhook_request("evt", ctx["order"]["id"], ctx["order"]["total"], timestamp=old)
    r = await client.post(URL, content=raw, headers=headers)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "SIGNATURE_EXPIRED"
    assert await count(PaymentEvent) == 0


async def test_duplicate_event_is_idempotent(client, ctx):
    raw, headers = webhook_request("evt_dup", ctx["order"]["id"], ctx["order"]["total"])
    first = await client.post(URL, content=raw, headers=headers)
    again = await client.post(URL, content=raw, headers=headers)
    assert first.json()["status"] == "processed"
    assert again.status_code == 200
    assert again.json() == {"status": "duplicate", "event_id": "evt_dup", "outcome": None}
    assert await count(PaymentEvent) == 1


async def test_concurrent_duplicate_deliveries_apply_once(client, ctx):
    raw, headers = webhook_request("evt_race", ctx["order"]["id"], ctx["order"]["total"])
    responses = await asyncio.gather(
        *[client.post(URL, content=raw, headers=headers) for _ in range(12)]
    )
    assert all(r.status_code == 200 for r in responses)
    assert sorted(r.json()["status"] for r in responses) == ["duplicate"] * 11 + ["processed"]
    assert await count(PaymentEvent) == 1


async def test_unknown_order(client, ctx):
    raw, headers = webhook_request("evt", "00000000-0000-0000-0000-000000000000", 100)
    r = await client.post(URL, content=raw, headers=headers)
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "ORDER_NOT_FOUND"
    assert await count(PaymentEvent) == 0


async def test_wrong_amount(client, ctx):
    raw, headers = webhook_request("evt", ctx["order"]["id"], ctx["order"]["total"] + 1)
    r = await client.post(URL, content=raw, headers=headers)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "AMOUNT_MISMATCH"
    assert (await _order(client, ctx))["payment_status"] == "PENDING"
    assert await count(PaymentEvent) == 0


async def test_already_paid_second_event_changes_nothing(client, ctx):
    await pay(client, ctx["order"], "evt_1")
    r = await pay(client, ctx["order"], "evt_2")
    assert r.json()["outcome"] == "IGNORED_ALREADY_PAID"
    raw, headers = webhook_request(
        "evt_3", ctx["order"]["id"], ctx["order"]["total"], type_="payment.failed"
    )
    r = await client.post(URL, content=raw, headers=headers)
    assert r.json()["outcome"] == "IGNORED_ALREADY_PAID"
    assert (await _order(client, ctx))["payment_status"] == "PAID"


async def test_failed_then_succeeded(client, ctx):
    raw, headers = webhook_request(
        "evt_f", ctx["order"]["id"], ctx["order"]["total"], type_="payment.failed"
    )
    r = await client.post(URL, content=raw, headers=headers)
    assert r.json()["outcome"] == "FAILED"
    assert (await _order(client, ctx))["payment_status"] == "FAILED"
    await pay(client, ctx["order"], "evt_s")
    assert (await _order(client, ctx))["payment_status"] == "PAID"


async def test_late_payment_after_cancellation(client, ctx):
    url = f"/api/orders/{ctx['order']['id']}/status"
    await client.post(
        url, json={"status": "CANCELLED"}, headers=bearer(ctx["customers"][0]["token"])
    )
    r = await pay(client, ctx["order"])
    assert r.json()["outcome"] == "REFUND_REQUIRED"
    order = await _order(client, ctx)
    assert order["status"] == "CANCELLED"  # never resurrected
    assert order["payment_status"] == "REFUND_REQUIRED"


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"{}",
        b'{"id": "e", "type": "payment.refunded", "data": {"order_id": "00000000-0000-0000-0000-000000000000", "amount": 1}}',
        b'{"id": "e", "type": "payment.succeeded", "data": {"order_id": "nope", "amount": 1}}',
        b'{"id": "e", "type": "payment.succeeded", "data": {"order_id": "00000000-0000-0000-0000-000000000000", "amount": -1}}',
    ],
)
async def test_malformed_payloads(client, ctx, body):
    from app.modules.payments.signing import sign_header

    headers = {
        "X-Signature": sign_header("whsec_test_secret", body),
        "Content-Type": "application/json",
    }
    r = await client.post(URL, content=body, headers=headers)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "INVALID_PAYLOAD"


async def test_unsigned_malformed_body_is_rejected_before_parsing(client):
    r = await client.post(URL, content=b"not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 401


async def test_signature_over_exact_bytes_with_unusual_formatting(client, ctx):
    # Pretty-printed with odd spacing: still valid because we verify the raw bytes.
    body = json.dumps(
        {
            "data": {"amount": ctx["order"]["total"], "order_id": ctx["order"]["id"]},
            "type": "payment.succeeded",
            "id": "evt_fmt",
        },
        indent=3,
    ).encode()
    from app.modules.payments.signing import sign_header

    r = await client.post(
        URL, content=body, headers={"X-Signature": sign_header("whsec_test_secret", body)}
    )
    assert r.status_code == 200
    assert r.json()["outcome"] == "APPLIED"


async def test_oversized_body(client):
    from app.modules.payments.signing import sign_header

    body = b"{" + b" " * (64 * 1024) + b"}"
    r = await client.post(
        URL, content=body, headers={"X-Signature": sign_header("whsec_test_secret", body)}
    )
    assert r.status_code == 413
