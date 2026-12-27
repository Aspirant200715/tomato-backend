# API contract

Interactive OpenAPI docs: `GET /docs` (raw schema at `/openapi.json`).

Authentication is `Authorization: Bearer <JWT>`. Tokens come from `POST /api/auth/login` or `POST /api/eval/actors`.

## Error format

Every error response has this shape:

```json
{"error": {"code": "ORDER_NOT_FOUND", "message": "Order was not found.", "details": {}}}
```

| Status | Meaning |
|---|---|
| 400 | Malformed input (for example, missing `Idempotency-Key`) |
| 401 | Missing or invalid token, or invalid webhook signature |
| 403 | Authenticated but not allowed (wrong role or not the owner) |
| 404 | Resource not found, or not visible to the caller |
| 409 | State, idempotency or concurrency conflict |
| 422 | Request body or parameter validation failed (`VALIDATION_ERROR`) |
| 429 | Rate limited (`RATE_LIMITED`, with a `Retry-After` header and `details.bucket` / `details.limit_per_minute`) |
| 503 | A dependency (Postgres or Redis) is unavailable |

### Rate limits

Limits use fixed 60 s windows in Redis. Authenticated requests are counted per actor (from the JWT), anonymous ones per client IP. `/health` and `/docs` are never limited.

| Bucket | Endpoints | Limit |
|---|---|---|
| `auth` | `POST /api/auth/login`, `/register` | 120 / min per IP |
| `eval` | `POST /api/eval/actors` | 120 / min per IP |
| `webhook` | `POST /api/payments/webhook` | 3000 / min per IP |
| `api` | everything else under `/api/` | 3000 / min per actor (or per IP without a token) |

AI support also has a soft limit of 6 LLM answers per minute per caller. Over it, the request still returns `200` with a deterministic answer and `"fallback_reason": "rate_limited"`. It is never `429`.

## Evaluator contracts (kept exactly)

### `POST /api/eval/actors`
Enabled only when `ENABLE_EVAL_ACTORS=true`; otherwise it returns 404.

```json
{"riders": 5, "restaurants": 2, "customers": 5, "near": {"lat": 12.9716, "lng": 77.5946}, "rider_capacity": 2}
```

Response `201`:

```json
{"riders": [{"id": "...", "token": "...", "capacity": 2}],
 "restaurants": [{"id": "...", "token": "..."}],
 "customers": [{"id": "...", "token": "..."}]}
```

Riders and restaurants are created within about 1 km of `near`. Riders get an initial location so they are dispatchable right away.

### `GET /api/riders/{id}/offers`
Returns `{"offers": [{"offer_id": "...", "order_id": "..."}]}`: the rider's own pending, unexpired offers.

### `POST /api/payments/webhook`
Body: `{"id": "evt_...", "type": "payment.succeeded", "data": {"order_id": "...", "amount": 12345}}`.

Header: `X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`.

| Result | Response |
|---|---|
| processed | `200 {"status": "processed", "event_id", "outcome": "APPLIED" / "FAILED" / "REFUND_REQUIRED" / "IGNORED_ALREADY_PAID"}` |
| duplicate event id | `200 {"status": "duplicate", "event_id", "outcome": null}` |
| no header | `401 SIGNATURE_MISSING` |
| bad or forged signature | `401 SIGNATURE_INVALID` |
| timestamp outside ±300 s | `401 SIGNATURE_EXPIRED` |
| bad JSON or schema, unsupported type | `422 INVALID_PAYLOAD` |
| amount differs from the order total | `422 AMOUNT_MISMATCH` |
| unknown order | `404 ORDER_NOT_FOUND` |
| body larger than 64 KB | `413 PAYLOAD_TOO_LARGE` |

Signing example, using a local test secret:

```python
import hashlib, hmac, json, time

secret = "whsec_local_dev"
body = json.dumps(
    {"id": "evt_1", "type": "payment.succeeded", "data": {"order_id": "<id>", "amount": 24000}}
).encode()
t = int(time.time())
sig = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
headers = {"X-Signature": f"t={t},v1={sig}", "Content-Type": "application/json"}
```

### Order JSON
Always contains `id`, `status` and `total`.

## Endpoints

The request and response details below are finalised per phase; `/docs` is authoritative for the running build.

| Method | Path | Role | Notes |
|---|---|---|---|
| GET | `/health` | public | liveness |
| GET | `/health/ready` | public | Postgres, Redis and worker checks; 503 when degraded |
| POST | `/api/auth/register` | public | creates a CUSTOMER, RESTAURANT or RIDER account |
| POST | `/api/auth/login` | public | returns `{"access_token", "token_type", "role", "user_id", "actor_id"}` |
| GET | `/api/auth/me` | any | the decoded caller |
| POST | `/api/orders` | CUSTOMER | `Idempotency-Key` header required |
| GET | `/api/orders/{id}` | owner customer, owning restaurant, assigned rider, ADMIN | |
| POST | `/api/orders/{id}/status` | per state machine | body `{"status": "ACCEPTED"}` |
| POST | `/api/riders/{id}/location` | RIDER (self) | body `{"lat", "lng"}` |
| GET | `/api/riders/{id}/offers` | RIDER (self) | evaluator shape |
| POST | `/api/riders/{id}/offers/{offerId}/accept` | RIDER (self) | atomic |
| POST | `/api/riders/{id}/offers/{offerId}/decline` | RIDER (self) | moves to the next rider |
| GET | `/api/orders/{id}/track` | owner customer, ADMIN | SSE; token by header or `?token=` |
| POST | `/api/payments/webhook` | provider (HMAC) | |
| POST | `/api/support/ask` | CUSTOMER (owner), ADMIN | `{"order_id", "question"}` |
| GET | `/api/support/delays` | ADMIN | delay classification of active orders |
| GET | `/api/admin/metrics?window_minutes=60` | ADMIN | invariants (all must be 0), dispatch latency p50/p95, outcome counts, backlog, runtime counters |
| POST | `/api/eval/actors` | public, flag-gated | evaluator fixtures |

## Orders

`POST /api/orders` requires the headers `Authorization: Bearer <customer token>` and `Idempotency-Key: <1-255 printable chars>`.

```json
{"restaurant_id": "...", "items": [{"name": "Masala Dosa", "quantity": 2, "unit_price": 12000}],
 "delivery": {"lat": 12.98, "lng": 77.60}}
```

- `201` means the order was created. `200` with `Idempotent-Replayed: true` means a replay of the same key and body.
- `409 IDEMPOTENCY_KEY_REUSED` means the same key was sent with a different body.
- `400 IDEMPOTENCY_KEY_REQUIRED` means the key is missing or malformed.
- `422 RESTAURANT_NOT_FOUND` or `VALIDATION_ERROR` means the body is invalid.

Prices are integers in paise, and `total` is computed by the server. If `delivery` is omitted, it defaults to about 1.1 km from the restaurant.

Order response:

```json
{"id": "...", "status": "PLACED", "total": 24000, "payment_status": "PENDING",
 "dispatch_status": "NOT_STARTED", "customer_id": "...", "restaurant_id": "...",
 "items": [{"name": "Masala Dosa", "quantity": 2, "unit_price": 12000}],
 "delivery": {"lat": 12.98, "lng": 77.6}, "version": 1, "created_at": "...", "updated_at": "..."}
```

`POST /api/orders/{id}/status` takes `{"status": "ACCEPTED", "reason": "optional"}`.

| From | To | Allowed roles | Guard |
|---|---|---|---|
| PLACED | ACCEPTED | RESTAURANT (owner), ADMIN | payment must be PAID (`409 PAYMENT_REQUIRED`) |
| PLACED | CANCELLED | CUSTOMER (owner), RESTAURANT (owner), ADMIN | |
| ACCEPTED | READY | RESTAURANT (owner), ADMIN | triggers async dispatch through the outbox |
| ACCEPTED | CANCELLED | RESTAURANT (owner), ADMIN | |
| READY | PICKED_UP | assigned RIDER, ADMIN | |
| READY | CANCELLED | ADMIN | |
| PICKED_UP | DELIVERED | assigned RIDER, ADMIN | releases rider capacity |
| PICKED_UP | CANCELLED | ADMIN | |

Errors:
- `409 INVALID_TRANSITION`: the pair is not allowed. `details.allowed` lists the legal next states.
- `403 TRANSITION_FORBIDDEN`: the caller's role is wrong for this transition.
- `404 ORDER_NOT_FOUND`: the caller is unrelated to the order.

## Rider locations

`POST /api/riders/{id}/location` takes the rider's own token and the body `{"lat": 12.97, "lng": 77.59}`. `latitude` and `longitude` are also accepted, and any client timestamp is ignored.

- `200 {"rider_id", "lat", "lng", "observed_at", "online": true}`: the ping was stored.
- `403 RIDER_MISMATCH`: the id belongs to another rider.
- `422 VALIDATION_ERROR`: latitude is outside [-90, 90] or longitude outside [-180, 180].
- `503 SERVICE_UNAVAILABLE`: Redis is down. The response includes `Retry-After`.

A rider whose last ping is more than 60 s old is offline: it is excluded from dispatch and its location is reported as stale.

## Offers and dispatch

| Endpoint | Success | Errors |
|---|---|---|
| `GET /api/riders/{id}/offers` | `{"offers": [{"offer_id", "order_id"}]}` with the rider's own pending, unexpired offers | `403 RIDER_MISMATCH` |
| `POST /api/riders/{id}/offers/{offerId}/accept` | `{"status": "ACCEPTED", "offer_id", "order_id", "rider_id", "assignment_id"}` | `404 OFFER_NOT_FOUND` (not this rider's offer), `409 OFFER_EXPIRED`, `409 OFFER_NOT_PENDING`, `409 ORDER_ALREADY_ASSIGNED`, `409 ORDER_NOT_AVAILABLE`, `409 RIDER_AT_CAPACITY`, `409 RIDER_OFFLINE` |
| `POST /api/riders/{id}/offers/{offerId}/decline` | `{"status": "DECLINED", "offer_id", "order_id"}`; the next rider is offered immediately | `404`, `409 OFFER_NOT_PENDING` / `OFFER_EXPIRED` |

**Dispatch order.** Normally the nearest fresh rider with a free slot within 5 km is offered first, then the nearest within 10 km.

**Surge.** Surge is on when more orders near this restaurant are waiting for a rider than there are riders with a free slot within 10 km. "Waiting" means READY in the last 30 minutes and not yet assigned. In surge, dispatch searches the full 10 km at once and offers the rider with the most free slots first, nearest first among equals. The offer records `radius_km: 10`, and the `dispatch.offered` event records `surge: true`.

`GET /api/orders/{id}` exposes `dispatch_status`, which is one of `NOT_STARTED`, `SEARCHING`, `OFFERED`, `ASSIGNED`, `NO_RIDER` or `CLOSED`. `NO_RIDER` is the honest "no rider assigned yet" state, and the order is retried automatically.

## AI support

`POST /api/support/ask`, with the owner customer's or an admin's token:

```json
{"order_id": "...", "question": "Where is my order?"}
```

```json
{"order_id": "...", "question": "Where is my order?",
 "answer": "Your order is ready at the restaurant. No rider has been assigned yet; we're finding one.",
 "source": "llm", "fallback_reason": null,
 "tools_used": ["get_order_status", "get_assigned_rider"],
 "delay": {"primary": "NO_RIDER_AVAILABLE", "reasons": ["NO_RIDER_AVAILABLE"], "evidence": {...}},
 "facts": {"status": "READY", "dispatch_status": "NO_RIDER", "rider": {"assigned": false, ...},
           "location": {"available": false, "reason": "no_rider_assigned"}, "eta": {...}}}
```

The tools, with exactly these names, are `get_order`, `get_order_status`, `get_assigned_rider`, `get_latest_rider_location`, `get_dispatch_history` and `get_eta`.

`GET /api/support/delays` (admin only) returns `{"summary": {"NO_RIDER_AVAILABLE": 3, ...}, "orders": [{"order_id", "status", "primary", "reasons", "evidence"}]}`.

## Live tracking (SSE)

`GET /api/orders/{id}/track` streams events to the owning customer or an admin. Other related roles get `403 TRACKING_FORBIDDEN`, and unrelated callers get `404`.

The browser `EventSource` API can't set headers, so the token can be sent either as `Authorization: Bearer <token>` or as `?token=<token>`. To resume, send the `Last-Event-ID` header or `?last_event_id=`.

```
retry: 3000

id: 1798305678123-0
event: snapshot
data: {"order_id": "...", "status": "READY", "dispatch_status": "ASSIGNED", "payment_status": "PAID",
       "rider": {"id": "...", "name": "...", "location": {"lat": 12.97, "lng": 77.59, "observed_at": "...",
       "age_seconds": 2.1, "fresh": true}},
       "eta": {"eta_minutes": 9, "method": "straight_line_estimate", "remaining_km": 2.6,
               "stale_location": false, "reason": null}, "restaurant": {...}, "delivery": {...}, "updated_at": "..."}

id: 1798305679001-0
event: location
data: {"lat": 12.971, "lng": 77.594, "observed_at": "2026-12-26T17:21:20+00:00"}

event: eta
data: {"eta_minutes": 8, "method": "straight_line_estimate", "remaining_km": 2.3, "stale_location": false, "reason": null}

event: status
data: {"status": "PICKED_UP", "dispatch_status": "ASSIGNED", "rider_id": "..."}

: heartbeat
```

- **`snapshot`** is sent first, so a late subscriber has the full state at once. `rider` is `null` until a rider is assigned. While it is `null`, `eta.eta_minutes` is `null` with `reason: "no_rider_assigned"`, so the stream never pretends a rider is on the way.
- **`location`** is sent on every ping from the assigned rider, and only for that rider's active orders.
- **`eta`** is sent whenever the estimated minute changes, and after every status change.
- **`status`** is sent for every committed status change and for rider assignment. It is published through the outbox, so it is never sent for a change that rolled back.
- **Heartbeat:** a comment line every 15 s keeps proxies from closing the connection.
- **Reconnect:** if the `Last-Event-ID` is still in the stream's retained window (the last 500 events, kept for 6 hours), only the missed events are replayed. Otherwise a fresh snapshot is sent.
- **End:** the stream closes after `DELIVERED` or `CANCELLED`, and in any case after 1 hour. The client reconnects with `Last-Event-ID`.

`GET /api/orders/{id}/tracking` returns the same state as the `snapshot` event, as plain JSON.
