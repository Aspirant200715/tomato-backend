"""Operational counters in one Redis hash, shared by every API and worker process.

Counters are best effort: a Redis error is logged and swallowed, so recording a metric can
never fail the request or job that triggered it. Everything that can be derived from
Postgres (offers, latencies, invariants) is computed at read time instead of counted here.
"""

import logging
from typing import cast

from redis.exceptions import RedisError

from app.integrations.redis import get_redis

logger = logging.getLogger("app.metrics")
KEY = "metrics:counters"

WEBHOOK_REJECTED = "webhook_rejected"
WEBHOOK_DUPLICATE = "webhook_duplicate"
SSE_OPENED = "sse_opened"
# shortcut: a process killed mid-stream never decrements, so this can drift upwards until
# Redis is flushed; a per-connection key with a TTL would be exact if it ever matters.
SSE_ACTIVE = "sse_active"
WORKER_FAILURES = "worker_task_failures"
SUPPORT_LLM = "support_llm_answers"
SUPPORT_FALLBACK = "support_fallback_answers"
RATE_LIMITED = "rate_limited"


async def incr(name: str, amount: int = 1) -> None:
    try:
        await get_redis().hincrby(KEY, name, amount)
    except RedisError:
        logger.warning("metric_dropped", extra={"metric": name})


async def snapshot() -> dict[str, int]:
    raw = cast(dict[str, str], await get_redis().hgetall(KEY))
    return {name: int(value) for name, value in raw.items()}
