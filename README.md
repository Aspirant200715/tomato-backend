# Tomato Live

Backend for real-time food delivery dispatch and rider tracking in a single city (about 50,000 orders a day). When a restaurant marks an order READY, an async worker offers it to the nearest available rider (or, when riders are scarce, to the free rider with the most spare capacity). Each offer expires in 30 seconds, after which the next rider gets it. Customers watch the rider move live over SSE, with an updating ETA.

Correctness under concurrency comes first. PostgreSQL constraints and row locks guarantee that an order never goes to two riders and that no rider ever exceeds their capacity.

**Live:** https://api-production-176c0a94.up.railway.app (API docs at [`/docs`](https://api-production-176c0a94.up.railway.app/docs), readiness at [`/health/ready`](https://api-production-176c0a94.up.railway.app/health/ready))

- Architecture, data model and trade-offs: [ARCHITECTURE.md](ARCHITECTURE.md)
- API contract: [docs/api-contract.md](docs/api-contract.md), live at `/docs`
- Policy decisions: [docs/engineering-decisions.md](docs/engineering-decisions.md)
- Database design: [docs/database-design.md](docs/database-design.md)

## Feature status

| Requirement | Status |
|---|---|
| Foundation: config, error format, health checks, Docker, CI | done |
| M1 Auth and roles (JWT) | done |
| M2 Order state machine and idempotent creation | done |
| M6 Signed payment webhook | done |
| M3 Rider locations (Redis GEO, 60 s offline) | done |
| M4 Async dispatch, 30 s offers, concurrency safety | done |
| M5 Live tracking (SSE) and ETA | done |
| M7 AI support with tool calls | done |
| G1 Integration tests for dispatch races | done |
| G2 Simulator (300 orders, 100 moving riders) and ops metrics | done |
| Bonus: rate limiting (Redis, per actor / per IP, 429 + Retry-After) | done |
| Bonus: surge-aware dispatch (widen radius, prefer free slots) | done |
| Bonus: batching | not implemented (see Known limitations) |

## Test logins

| Role | Email | Password |
|---|---|---|
| Customer | `customer@tomato.demo` | `tomato-demo-2026` |
| Restaurant | `restaurant@tomato.demo` | `tomato-demo-2026` |
| Rider | `rider@tomato.demo` | `tomato-demo-2026` |
| Admin | `admin@tomato.demo` | available on request; not published, because admins can cancel any order |

Admin only adds read-only ops views (`GET /api/admin/metrics`, `GET /api/support/delays`); every graded flow works with the customer, restaurant and rider roles.

Log in with `POST /api/auth/login` and use the `access_token` as `Authorization: Bearer <token>`. In `/docs`, click **Authorize** and paste the token.

The evaluator fixture `POST /api/eval/actors` is enabled on the live deployment and returns ready-to-use tokens for any number of riders, restaurants and customers. It is the quickest way to try the full flow.

## Try it

```bash
BASE=https://api-production-176c0a94.up.railway.app

# 1. Actors with tokens (one rider, one restaurant, one customer near a point)
curl -s -X POST $BASE/api/eval/actors -H 'content-type: application/json' \
  -d '{"riders":1,"restaurants":1,"customers":1,"near":{"lat":12.9716,"lng":77.5946},"rider_capacity":2}'

# 2. Customer places an order (retrying with the same key returns the same order)
curl -s -X POST $BASE/api/orders -H "Authorization: Bearer $CUSTOMER" \
  -H "Idempotency-Key: $(uuidgen)" -H 'content-type: application/json' \
  -d '{"restaurant_id":"'$RESTAURANT_ID'","items":[{"name":"Dosa","quantity":2,"unit_price":12000}],"delivery":{"lat":12.98,"lng":77.60}}'

# 3. Payment provider confirms (signed webhook, see below), restaurant accepts and marks READY
curl -s -X POST $BASE/api/orders/$ORDER_ID/status -H "Authorization: Bearer $RESTAURANT" \
  -H 'content-type: application/json' -d '{"status":"ACCEPTED"}'
curl -s -X POST $BASE/api/orders/$ORDER_ID/status -H "Authorization: Bearer $RESTAURANT" \
  -H 'content-type: application/json' -d '{"status":"READY"}'

# 4. Rider pings, sees the offer within about a second, accepts it
curl -s -X POST $BASE/api/riders/$RIDER_ID/location -H "Authorization: Bearer $RIDER" \
  -H 'content-type: application/json' -d '{"lat":12.975,"lng":77.595}'
curl -s $BASE/api/riders/$RIDER_ID/offers -H "Authorization: Bearer $RIDER"
curl -s -X POST $BASE/api/riders/$RIDER_ID/offers/$OFFER_ID/accept -H "Authorization: Bearer $RIDER"

# 5. Customer tracks live over SSE, and asks support
curl -N "$BASE/api/orders/$ORDER_ID/track?token=$CUSTOMER"
curl -s -X POST $BASE/api/support/ask -H "Authorization: Bearer $CUSTOMER" \
  -H 'content-type: application/json' -d '{"order_id":"'$ORDER_ID'","question":"Where is my order?"}'
```

### Signing a payment webhook

`X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`. Signatures older than 5 minutes are rejected, and a repeated event id returns `200 {"status":"duplicate"}` without being applied again.

```bash
BODY='{"id":"evt_123","type":"payment.succeeded","data":{"order_id":"'$ORDER_ID'","amount":24000}}'
T=$(date +%s)
SIG=$(printf '%s.%s' "$T" "$BODY" | openssl dgst -sha256 -hmac "$PAYMENT_WEBHOOK_SECRET" -hex | sed 's/^.* //')
curl -s -X POST $BASE/api/payments/webhook -H "X-Signature: t=$T,v1=$SIG" \
  -H 'content-type: application/json' --data "$BODY"
```

### SSE events

`snapshot` (full state on connect), `location` `{lat, lng, observed_at}`, `eta` `{eta_minutes, method, remaining_km, stale_location, reason}` and `status` `{status, dispatch_status, rider_id}`, with a `: heartbeat` comment every 15 s. Reconnect with `Last-Event-ID` to replay missed events. The stream closes after DELIVERED or CANCELLED. Full details are in [docs/api-contract.md](docs/api-contract.md).

## Simulator and results

`scripts/simulator.py` drives a deployment through the public API only:
- moving riders that ping every 5 s and poll offers every second;
- orders arriving at a steady rate, paid by signed webhooks;
- restaurants accepting orders and marking them READY;
- riders accepting, picking up and delivering;
- SSE tracking for a sample of orders.

It is adversarial on purpose:
- **Double tap:** every accept is sent twice at the same time.
- **Retries:** 10% of orders are created twice in parallel with the same Idempotency-Key, and 10% of webhooks are replayed.
- **Poaching:** 5% of offers are also accepted by a different rider.
- **Timeouts:** 6% of offers are ignored or declined, which forces timeouts and re-offers.

At the end it reads every order back from the server and checks the admin invariants.

```bash
PAYMENT_WEBHOOK_SECRET=... ADMIN_TOKEN=... uv run python -m scripts.simulator \
  --base-url http://localhost:8080 --riders 100 --orders 300 --duration 120
```

The exit code is 1 if anything is violated: a double assignment, a rider over capacity, a poached offer, an idempotency mismatch or a lost order.

Results, local Docker stack with one API process and one worker process, 100 riders (capacity 2), 300 orders over 120 s:

| Measure | Result |
|---|---|
| Orders delivered | 300 / 300 |
| Double assignments / riders over capacity / load drift | 0 / 0 / 0 |
| Double-tap accepts | 300, exactly one winner each (the second gets `409 OFFER_NOT_PENDING`) |
| Poach attempts | 14, all `404` |
| Idempotent create retries | 31, all returned the same order |
| READY to first offer (server) | p50 18 ms, p95 31 ms |
| READY to assigned (server) | p50 0.59 s, p95 1.1 s; max 31.5 s (an ignored offer timed out after 30 s and moved to the next rider) |
| HTTP | 20,218 requests at 143 req/s; accept p95 28 ms, ping p95 9 ms, offer poll p95 8 ms |
| SSE | 20 streams, all closed by the server after delivery |

### Live deployment

The simulator ran against the Railway deployment, from a single client machine in India to the Amsterdam region: 100 riders and 300 orders over 120 s. The first two live runs exposed two queueing bugs that the fast local stack had hidden. Each fix was measured with a fresh run:

| Live run | Change | Server: READY to first offer, p50 / p95 | Server: READY to assigned, p50 | Delivered | Double assignments / over capacity |
|---|---|---|---|---|---|
| 1 | baseline, 1 API and 1 worker process | 37 s / 78 s | 42 s | 299/300 | 0 / 0 |
| 2 | one queued dispatch job per order (#18) | 25 s / 56 s | 32 s | 300/300 | 0 / 0 |
| 3 | one queued outbox pass (#19), worker `--concurrency=2` | 0.17 s / 1.1 s | 5.8 s | 300/300 | 0 / 0 |
| 4 | API `WEB_CONCURRENCY=2` | **0.06 s / 0.59 s** | **4.7 s** | **300/300** | **0 / 0** |

In run 4, the server also handled:
- 300 double-tap accepts, each with exactly one winner;
- 13 poach attempts, all `404`;
- 30 idempotent retries, each returning the same order;
- 20 SSE streams, all closed by the server after delivery.

Server-side request times in run 4, from the API's request logs:

| Endpoint | p50 | p95 |
|---|---|---|
| offer poll | 10 ms | 20 ms |
| location ping | 21 ms | 69 ms |
| accept | 43 ms | 108 ms |
| status change | 46 ms | 237 ms |

**Root causes found by the live runs.** On Railway each database round trip takes a few milliseconds, against well under one locally, so a single worker process fell behind. Two things then fed the backlog:
- **Duplicate dispatch jobs.** The retry sweep re-enqueued every waiting order every 2 s with no dedupe, so an order stuck in the queue gained a duplicate job each time.
- **One publish job per commit.** The outbox was kicked after every commit, about 1,200 tasks in three minutes, and most found nothing to publish.

The fix was one queued job per order and one queued publish pass, using a Redis `SET NX` guard that the job releases when it starts. Two worker and two API processes then gave the headroom. Worker CPU never went above 0.4 vCPU: the problem was queueing, not compute.

**Client-side latency.** Seen from the client, request times were p50 0.4–2 s and p95 about 8 s. That is mostly the network path from one machine in India to Amsterdam, multiplied by about 200 concurrent connections. The server-side table above shows the application's share. READY to assigned also includes the rider's 1 s poll interval and that client-side delay.

`GET /api/admin/metrics` (admin) reports the same invariants plus dispatch latency, offer outcomes, the outbox and queue backlog, stale riders, SSE connections, webhook rejections and duplicates, rate-limited requests, and AI versus fallback answers.

## Tech stack

Python 3.12, FastAPI, SQLAlchemy 2 (async) with asyncpg, Alembic, PostgreSQL 16, Redis 7 (GEO, Streams, broker), Celery, Pytest, Docker Compose, deployed on Railway.

## Run locally

Prerequisites: Docker with Compose, and [uv](https://docs.astral.sh/uv/) for running tests outside Docker.

```bash
cp .env.example .env          # then set SECRET_KEY and PAYMENT_WEBHOOK_SECRET
docker compose up --build     # db, redis, migrations, api, worker
```

- API: http://localhost:8080. Docs: http://localhost:8080/docs.
- Readiness check: `curl localhost:8080/health/ready` should report Postgres, Redis and the worker as `ok`.

Host ports are 8080 (API), 55432 (Postgres) and 56379 (Redis), chosen to avoid clashing with local services.

### Without Docker for the app

```bash
docker compose up -d db redis
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --port 8080
uv run celery -A app.workers.celery_app worker -B --loglevel=INFO
```

## Tests and quality gates

Tests run against real PostgreSQL and Redis, because the concurrency tests need real row locks. With `docker compose up -d db redis` running:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy app scripts
uv run pytest -q
```

CI runs the same steps on every pull request, plus `alembic check` and a Docker build.

## Environment variables

See [.env.example](.env.example). Never commit real secrets.

| Variable | Purpose |
|---|---|
| `APP_ENV` | `development`, `test` or `production` (production refuses to start without real secrets) |
| `SECRET_KEY` | JWT signing key |
| `DATABASE_URL` | Postgres URL (`postgresql://` URLs are converted to asyncpg automatically) |
| `REDIS_URL` | Redis for GEO, streams and cache |
| `CELERY_BROKER_URL` | optional; defaults to `REDIS_URL` with db 1 |
| `PAYMENT_WEBHOOK_SECRET` | HMAC secret for the payment webhook |
| `ENABLE_EVAL_ACTORS` | enables `POST /api/eval/actors` (off by default) |
| `RATE_LIMIT_ENABLED` | Redis rate limiting (on by default; limits in [docs/api-contract.md](docs/api-contract.md#rate-limits)) |
| `DISPATCH_RADIUS_KM`, `DISPATCH_MAX_RADIUS_KM` | search radius and expansion limit |
| `OFFER_TTL_SECONDS` | offer expiry (30) |
| `RIDER_OFFLINE_SECONDS` | ping silence before a rider counts as offline (60) |
| `LLM_API_KEY`, `LLM_MODEL` | Groq key and model for AI support (empty means template answers only) |
| `WEB_CONCURRENCY` | uvicorn worker processes (default 1; 2 in production) |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | SQLAlchemy pool per process (10 and 10) |

## Deployment

Railway runs:
- one **api** service and one **worker** service, both built from this repo's Dockerfile;
- managed **PostgreSQL** and **Redis**.

`alembic upgrade head` runs as the pre-deploy command on every release. Merges to `main` deploy automatically once CI passes.

Production variables, set on the Railway services rather than in the repo:
- `APP_ENV=production`
- `SECRET_KEY`
- `PAYMENT_WEBHOOK_SECRET`
- `ENABLE_EVAL_ACTORS=true` for the evaluation period
- `WEB_CONCURRENCY=2` on the api service, which sets the uvicorn worker processes
- `LLM_API_KEY` and `LLM_MODEL`
- `DATABASE_URL` and `REDIS_URL`, which reference the managed services

The worker start command is `celery -A app.workers.celery_app worker -B --loglevel=INFO --concurrency=2`.

Seed the demo logins once with `railway ssh --service api -- python -m scripts.seed`, after setting `SEED_ADMIN_PASSWORD` and `SEED_DEMO_PASSWORD`.

## AI usage log

**In the product.** `POST /api/support/ask` uses Groq's OpenAI-compatible API. The model chain is `openai/gpt-oss-120b`, then `openai/gpt-oss-20b`, then `qwen/qwen3.8-27b`; each model is skipped while it is rate-limited.
- **Tools:** the model can only call six read-only tools, bound to the order the caller is already authorised to see.
- **Grounding guard:** every answer is checked against the facts before it is returned. A wrong status, an invented rider or an ETA that doesn't match causes the answer to be rejected.
- **Fallback:** a rejected answer, a timeout or an exhausted quota returns a deterministic answer built from the same facts, marked `source: "fallback"`.
- **Delay classification:** decided by rules, never by the model.

**In development.** I used an AI coding assistant (Claude Code) throughout:
- reading the brief and turning it into the phased plan in the GitHub issues;
- drafting code, tests and docs;
- debugging.

Design decisions and trade-offs are recorded in [docs/engineering-decisions.md](docs/engineering-decisions.md) and were reviewed phase by phase through pull requests. Every change went through the same gates as hand-written code:
- ruff, mypy strict and the test suite against real Postgres and Redis;
- the race tests;
- end-to-end runs against the live deployment.

Examples where the AI's first attempt was wrong and was caught by tests or live runs:
- a deadlock that a randomised race test exposed, fixed by taking rider locks with `SKIP LOCKED`;
- a late accept that left an offer PENDING;
- SSE status events that showed the current state instead of the transition;
- a grounding check that rejected correct answers written with curly apostrophes;
- two job-queue amplification bugs, invisible locally and found only by the live load test (see [Live deployment](#live-deployment));
- a first version of surge detection that counted waiting orders citywide, so old stuck orders could have switched off nearest-rider dispatch. It was caught in a local run before merging.

## Known limitations

- **ETA** is straight-line distance at an assumed city speed plus a buffer, not road routing. Responses label it `straight_line_estimate`.
- **Offers are sequential and pulled.** One rider at a time is offered an order, and riders poll `GET /offers`. When riders are scarce, assignment can take 30 s per ignored offer. Pushing offers over SSE or WebSocket would remove the polling.
- **One worker replica.** Beat is embedded in the worker (`-B`), so the worker must run as a single replica; it runs 2 pool processes. Scaling out means moving beat to its own process. Running two would be wasteful but still correct, because every job is idempotent.
- **AI quota.** The Groq free tier allows about 10 requests a minute and 100 a day per model. Beyond that, answers are deterministic (`source: "fallback"`).
- **Payments are mocked.** Paying for a cancelled order marks it `REFUND_REQUIRED`; no refund is executed.
- **No batching.** A rider with spare capacity can be offered a second order, but each offer is decided on its own. Orders from the same restaurant are not deliberately grouped. Batching would change the single-assignment flow that the race tests protect, so it was left out rather than added late.
- **Rate limits are approximate.** They use fixed windows, so a burst at a window boundary can reach up to twice the limit. Per-IP limits trust `X-Forwarded-For` from the proxy, so a client can spoof them. The per-actor limits, keyed on the signed JWT, are the ones that hold.
- **Webhook replay window.** A replay older than 5 minutes is rejected as `401 SIGNATURE_EXPIRED` rather than answered as a duplicate. Within the window it gets `200 duplicate`.
- **The SSE gauge** in `/api/admin/metrics` can drift upwards if a process is killed mid-stream. The `sse_opened` counter is exact.
- **Single region.** The deployment runs in Railway's Amsterdam region, which adds network round-trip time for clients in India. Server-side latencies are unaffected.
- **Evaluator endpoint.** `/api/eval/actors` is enabled for the evaluation period and lets anyone create test accounts. It should be turned off afterwards.
