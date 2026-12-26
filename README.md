# Tomato Live

Backend for real-time food delivery dispatch and rider tracking in a single city (about 50,000 orders a day). When a restaurant marks an order READY, an async worker offers it to the nearest available rider. Each offer expires in 30 seconds, after which the next rider gets it. Customers watch the rider move live over SSE, with an updating ETA.

Correctness under concurrency comes first. PostgreSQL constraints and row locks guarantee that an order never goes to two riders and that no rider ever exceeds their capacity.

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
| M5 Live tracking (SSE) and ETA | planned (#6) |
| M7 AI support with tool calls | planned (#7) |
| G1 Integration tests for dispatch races | done |
| G2 Simulator (200 orders, 100 moving riders) | planned (#8) |
| Bonus: rate limiting, batching, surge | planned (#9) |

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
uv run mypy app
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
| `DISPATCH_RADIUS_KM`, `DISPATCH_MAX_RADIUS_KM` | search radius and expansion limit |
| `OFFER_TTL_SECONDS` | offer expiry (30) |
| `RIDER_OFFLINE_SECONDS` | ping silence before a rider counts as offline (60) |
| `LLM_API_KEY`, `LLM_MODEL` | Groq key and model for AI support (empty means template answers only) |

## Deployment

Railway runs:
- one **api** service and one **worker** service, both built from this repo's Dockerfile;
- managed **PostgreSQL** and **Redis**.

`alembic upgrade head` runs as the pre-deploy command on every release.

## AI usage log

To be completed.

## Known limitations

To be completed.
