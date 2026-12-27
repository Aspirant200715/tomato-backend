# Architecture

Tomato Live is a **modular monolith**: one codebase and one Docker image, run as two process types.

- **api**: FastAPI with uvicorn. Handles HTTP, SSE streams and webhooks.
- **worker**: Celery worker with embedded beat. Handles dispatch, offer expiry, offline sweeps and outbox publishing.

PostgreSQL is the source of truth. Redis holds fast-changing, disposable state: current rider positions, the job queue, tracking event streams and operational counters.

```mermaid
flowchart LR
    C[Customer] -->|REST + SSE| API
    R[Restaurant] -->|REST| API
    D[Rider] -->|REST: pings, offers, accept| API
    P[Payment provider] -->|signed webhook| API

    subgraph API[api process - FastAPI]
        AUTH[auth]
        ORD[orders + state machine]
        PAY[payments]
        RID[riders]
        DISP_API[offers / accept]
        TRK[tracking SSE]
        SUP[support]
    end

    subgraph WORKER[worker process - Celery + beat]
        OUTBOX[outbox publisher]
        DISP[dispatch]
        EXP[offer expiry]
        OFF[offline sweep]
    end

    API -->|transactions| PG[(PostgreSQL<br/>orders, offers, assignments,<br/>payments, outbox)]
    API -->|GEOADD / last-seen / XADD| RD[(Redis<br/>GEO, streams, broker)]
    WORKER --> PG
    WORKER --> RD
    OUTBOX -->|enqueue jobs| RD
    RD -->|jobs| DISP
    SUP -->|tool calls| LLM[Groq LLM]
```

## Modules

| Module | Responsibility |
|---|---|
| `app/modules/auth` | Registration, login, JWT, password hashing, role and ownership checks |
| `app/modules/orders` | Order creation with idempotency, the state machine, order reads, event history |
| `app/modules/payments` | HMAC webhook verification, replay protection, payment state |
| `app/modules/riders` | Location pings, freshness, nearest-rider lookup, offers listing |
| `app/modules/dispatch` | Candidate selection, offer lifecycle, atomic acceptance, capacity release |
| `app/modules/tracking` | SSE stream, snapshots, reconnect, ETA |
| `app/modules/support` | Authorised order tools, LLM orchestration, delay classification |
| `app/modules/eval` | Evaluator fixture endpoint, disabled unless `ENABLE_EVAL_ACTORS=true` |
| `app/modules/ops` | Admin metrics: invariants, dispatch latency, backlog, counters |
| `app/workers` | Celery app and tasks |
| `app/integrations` | Redis client, LLM client |
| `scripts` | Load simulator and the idempotent seed for demo logins |

Routes stay thin: they validate input, resolve the caller and call a service. Services own transactions. Status is changed only by `orders/state_machine.py`.

## Order flow

```mermaid
sequenceDiagram
    participant C as Customer
    participant A as API
    participant PG as PostgreSQL
    participant W as Worker
    participant RD as Redis
    participant R as Rider

    C->>A: POST /api/orders (Idempotency-Key)
    A->>PG: order + items + payment(PENDING) + idempotency record (1 tx)
    Note over A: provider -> POST /api/payments/webhook (HMAC verified, event id unique)
    A->>PG: payment PAID
    Note over A: restaurant -> status ACCEPTED, then READY
    A->>PG: status READY + order_event + outbox row (1 tx)
    W->>PG: claim outbox rows (FOR UPDATE SKIP LOCKED)
    W->>RD: enqueue dispatch job
    W->>RD: GEOSEARCH nearest riders
    W->>PG: lock order, create PENDING offer (expires now()+30s)
    R->>A: GET /api/riders/{id}/offers
    R->>A: POST .../offers/{offerId}/accept
    A->>PG: lock order -> rider -> offer, conditional updates, insert ACTIVE assignment (1 tx)
    R->>A: location pings every 5 s
    A->>RD: GEOADD + last-seen + XADD order stream
    C->>A: GET /api/orders/{id}/track (SSE)
    A-->>C: snapshot, location, eta, status events
```

## Correctness under concurrency

PostgreSQL enforces every invariant. Redis only narrows down the candidate list.

| Invariant | Enforced by |
|---|---|
| One active rider per order | Partial unique index `assignments(order_id) WHERE status='ACTIVE'`; order row lock in the accept transaction |
| One pending offer per order (sequential offers) | Partial unique index `rider_offers(order_id) WHERE status='PENDING'` |
| Rider never above capacity | `CHECK (active_load BETWEEN 0 AND capacity)` and `UPDATE ... SET active_load = active_load + 1 WHERE active_load < capacity` with a row-count check |
| Late accept is rejected | `expires_at > now()` evaluated by the database inside the accept transaction; expiry uses a conditional `PENDING -> EXPIRED` update on the same row |
| Capacity released exactly once | Release only through a conditional `assignment ACTIVE -> COMPLETED/CANCELLED` update in the same transaction |
| Webhook applied once | Unique `payment_events.provider_event_id` |
| No duplicate orders | Unique `(customer_id, idempotency_key)` |
| No lost status writes | Order row lock (`SELECT ... FOR UPDATE`) for every transition |

Lock order is always **order, then rider, then offer** in every code path, which prevents deadlocks between accept, expiry and cancellation.

Jobs are delivered at least once (Celery `acks_late`). Every task re-reads database state and only acts through conditional updates, so running a job twice is safe.

## Why these choices

- **Redis GEO over PostGIS for current positions.** Pings arrive every 5 seconds per rider, and only the latest position matters for dispatch. Redis does `GEOADD` and `GEOSEARCH` in memory in O(log N), and none of these writes touch Postgres. PostGIS would be the better choice for location history or complex spatial queries, which are out of scope.
- **Transactional outbox.** A database commit and a queue publish can't be atomic. Writing the event in the same transaction as `READY` means a dispatch can never be lost and never runs for a rolled-back transition.
- **Sequential offers.** One pending offer per order keeps the accept path simple and lets the database prove the single-assignment rule. Simultaneous offers would need extra reservations for little gain at this scale.
- **SSE over WebSocket.** Tracking is one-way (server to customer). SSE runs over plain HTTP, reconnects natively with `Last-Event-ID`, and works through proxies.
- **Modular monolith.** At 50k orders a day (about 0.6 per second on average, with peaks around 10x that), one database and one worker pool are enough. Module boundaries allow a split later if load ever measures higher.

## Observability

- **Logs.** Every log line is JSON with a `request_id`, which is also returned in the `X-Request-ID` header. Tokens and secrets are redacted.
- **Health.** `/health/ready` checks Postgres, Redis and the worker heartbeat.
- **Metrics.** `GET /api/admin/metrics` derives most numbers from Postgres at read time, so they can't drift from the truth:
  - invariants that must all be 0: orders assigned more than once, two accepted offers for one order, riders over capacity, `active_load` that disagrees with the active assignments, and orders picked up without an assignment;
  - READY to first offer and READY to assigned, as p50, p95 and max;
  - offer and payment-event outcomes;
  - the unpublished outbox, overdue offer expiries and Celery queue depth.

  A small Redis hash adds the counters that the database doesn't see: webhook rejections and duplicates, SSE streams, worker task failures, and AI versus fallback answers.

## Scaling: what is measured and what breaks first

On the live deployment (2 API and 2 worker processes), 100 moving riders and 300 orders in 2 minutes gave: READY to first offer p50 60 ms and p95 0.59 s; accept p95 108 ms server-side; zero violations. The README records how the live runs exposed and fixed two queue-amplification bugs. Locally, with one API process and one worker, the same load ran at 143 req/s.
- Zero double assignments and zero capacity violations.
- READY to first offer: p50 18 ms.
- Accept: p95 28 ms.
- Single-process ping ingestion was benchmarked at about 420 pings/s. 100 riders pinging every 5 s produce 20 pings/s.

At 10x (about 6 orders/s at peak and 1,000+ riders), the order in which things give way is:
1. **Offer polling** dominates request volume (one GET per rider per second). Push offers over SSE or WebSocket, or lengthen the poll interval.
2. **The API process.** It is stateless, so add uvicorn workers or replicas behind the load balancer. SSE fans out through Redis Streams, so replicas need no coordination.
3. **The dispatch worker.** Raise Celery concurrency and move beat into its own process, so that worker replicas can scale. Dispatch jobs for different orders only contend on rider rows, which are locked with `SKIP LOCKED`.
4. **The Postgres connection count.** Size the pool per process, or add PgBouncer.

Redis GEO stays O(log N) per ping and per search. It is not the bottleneck at city scale.

## Data model

See [docs/database-design.md](docs/database-design.md) for every table, constraint and index.

```mermaid
erDiagram
    users ||--o| restaurants : owns
    users ||--o| riders : is
    users ||--o{ orders : places
    restaurants ||--o{ orders : receives
    orders ||--|{ order_items : contains
    orders ||--|| payments : has
    orders ||--o{ order_events : logs
    orders ||--o{ rider_offers : offered
    riders ||--o{ rider_offers : receives
    orders ||--o{ assignments : assigned
    riders ||--o{ assignments : carries
    payments ||--o{ payment_events : from
```

## Process topology (deployment)

| Process | Command | Instances |
|---|---|---|
| api | `uvicorn app.main:app`, `WEB_CONCURRENCY=2` | 1 replica with 2 processes; stateless, so more can be added (SSE fans out through Redis Streams) |
| worker | `celery -A app.workers.celery_app worker -B --concurrency=2` | 1 replica with 2 pool processes (beat is embedded, so exactly one replica runs beat) |
| migrations | `alembic upgrade head` | Pre-deploy step on every release |
| PostgreSQL 16 | managed | 1 |
| Redis 7 | managed | 1 |

Trade-offs and policies are recorded in [docs/engineering-decisions.md](docs/engineering-decisions.md). The HTTP contract is in [docs/api-contract.md](docs/api-contract.md).
