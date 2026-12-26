import time
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.database import SessionLocal
from app.integrations.redis import get_redis
from app.workers.tasks import HEARTBEAT_KEY

router = APIRouter(tags=["health"])
WORKER_STALE_SECONDS = 30


@router.get("/health")
async def liveness() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready")
async def readiness() -> JSONResponse:
    checks: dict[str, Any] = {}
    try:
        async with SessionLocal() as session:
            await session.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception:
        checks["postgres"] = "unavailable"
    try:
        redis = get_redis()
        await redis.ping()
        checks["redis"] = "ok"
        beat = await redis.get(HEARTBEAT_KEY)
        fresh = beat is not None and time.time() - int(beat) < WORKER_STALE_SECONDS
        checks["worker"] = "ok" if fresh else "stale"
    except Exception:
        checks["redis"] = checks.get("redis", "unavailable")
        checks["worker"] = "unknown"
    healthy = all(v == "ok" for v in checks.values())
    return JSONResponse(
        {"status": "ok" if healthy else "degraded", "checks": checks},
        status_code=200 if healthy else 503,
    )
