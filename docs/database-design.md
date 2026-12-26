# Database design

Conventions:
- UUID primary keys, except `outbox_events` and `order_events`, which use `BIGINT` identity for ordering.
- All timestamps are `timestamptz` in UTC.
- Money is a `BIGINT` count of paise, never a float.
- Every foreign key is indexed.
- Constraint names follow the convention in `app/database.py`, so migrations are deterministic.

## Tables

### users
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| email | text | `UNIQUE`, stored lower-case |
| password_hash | text | argon2id |
| role | text | `CHECK role IN ('CUSTOMER','RESTAURANT','RIDER','ADMIN')` |
| name | text | |
| created_at | timestamptz | |

### restaurants
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| user_id | uuid FK users | `UNIQUE`; one restaurant per restaurant account |
| name | text | |
| latitude, longitude | double | `CHECK` ranges |

### riders
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| user_id | uuid FK users | `UNIQUE` |
| name | text | |
| capacity | int | `CHECK capacity > 0` |
| active_load | int | `CHECK active_load >= 0 AND active_load <= capacity` |
| status | text | `ONLINE` / `OFFLINE`; mirrors ping freshness for ops visibility |
| updated_at | timestamptz | |

### orders
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| customer_id | uuid FK users | indexed |
| restaurant_id | uuid FK restaurants | indexed |
| status | text | `PLACED, ACCEPTED, READY, PICKED_UP, DELIVERED, CANCELLED` |
| payment_status | text | `PENDING, PAID, FAILED, REFUND_REQUIRED` |
| dispatch_status | text | `NOT_STARTED, SEARCHING, OFFERED, ASSIGNED, NO_RIDER, CLOSED` |
| total | bigint | paise, `CHECK total >= 0` |
| delivery_lat, delivery_lng | double | drop location used for ETA |
| dispatch_attempts | int | number of offers made |
| version | int | incremented on each transition |
| ready_at, created_at, updated_at | timestamptz | |

Index: `(status, dispatch_status)`, used by the dispatch retry sweep.

### order_items
`id, order_id FK, item_name, quantity CHECK > 0, unit_price BIGINT CHECK >= 0`.

### idempotency_records
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| customer_id | uuid FK users | |
| idempotency_key | text | at most 255 characters |
| request_hash | text | SHA-256 of the canonical JSON body |
| order_id | uuid FK orders | |
| created_at | timestamptz | |

`UNIQUE (customer_id, idempotency_key)`.

### rider_offers
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| order_id | uuid FK orders | |
| rider_id | uuid FK riders | |
| status | text | `PENDING, ACCEPTED, DECLINED, EXPIRED, CANCELLED` |
| distance_m | int | distance at offer time |
| expires_at | timestamptz | set from database `now()` plus the TTL |
| responded_at, created_at | timestamptz | |

- `UNIQUE (order_id) WHERE status = 'PENDING'`: sequential offers are enforced by the database.
- `INDEX (rider_id) WHERE status = 'PENDING'`: offers listing and pending-load counts.
- `INDEX (expires_at) WHERE status = 'PENDING'`: expiry sweep.

### assignments
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| order_id | uuid FK orders | |
| rider_id | uuid FK riders | indexed |
| offer_id | uuid FK rider_offers | `UNIQUE` |
| status | text | `ACTIVE, COMPLETED, CANCELLED` |
| assigned_at, completed_at | timestamptz | |

`UNIQUE (order_id) WHERE status = 'ACTIVE'`: never two riders for one order.

### payments
`id, order_id FK UNIQUE, amount BIGINT, status (PENDING/SUCCEEDED/FAILED), provider_reference, updated_at`.

### payment_events
`id, provider_event_id UNIQUE, order_id, event_type, amount, outcome (APPLIED/IGNORED_*), payload jsonb, processed_at`.

### order_events (audit trail)
`id BIGINT identity, order_id FK, event_type, from_status, to_status, actor_id, actor_role, metadata jsonb, created_at`. Index `(order_id, id)`.

### outbox_events
`id BIGINT identity, aggregate_type, aggregate_id, event_type, payload jsonb, created_at, published_at NULL, attempts`. Partial index `(id) WHERE published_at IS NULL`.

## Redis keys (not authoritative)

| Key | Type | Purpose |
|---|---|---|
| `riders:locations` | GEO (sorted set) | latest position per rider id |
| `riders:last_seen` | sorted set | score is the server unix time of the last ping |
| `order:{id}:events` | stream (capped) | tracking events for SSE replay |
| `worker:heartbeat` | string with TTL | worker and beat liveness |
| Celery broker (db 1) | lists | job queue |

Losing Redis loses no business data. Positions refill within one ping interval (5 s), and tracking streams can be rebuilt from Postgres for snapshots.
