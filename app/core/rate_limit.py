"""Redis fixed-window rate limiting, as pure ASGI middleware (SSE streams pass untouched).

Authenticated requests are limited per actor (from the JWT), anonymous ones per client IP.
Limits sit far above legitimate use: the evaluator's 100 riders and 300 orders in two
minutes (one IP, one token per actor) never get near them. They exist to stop runaway
clients and login floods. If Redis is down the request is allowed:
availability beats limiting.
"""

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import cast

from redis.exceptions import RedisError
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import get_settings
from app.core import metrics
from app.core.exceptions import error_body
from app.core.security import decode_access_token
from app.integrations.redis import get_redis

logger = logging.getLogger("app.rate_limit")
WINDOW_SECONDS = 60


@dataclass(frozen=True, slots=True)
class Rule:
    bucket: str
    method: str
    path: re.Pattern[str]
    per_minute: int
    by_ip: bool = False  # True: always per IP (endpoints that are called before login)


# First match wins. shortcut: fixed windows allow up to 2x the limit across a window
# boundary; a sliding window (sorted set per key) is the upgrade if that ever matters.
RULES = [
    Rule("auth", "POST", re.compile(r"^/api/auth/(login|register)$"), 120, by_ip=True),
    Rule("eval", "POST", re.compile(r"^/api/eval/actors$"), 120, by_ip=True),
    # The signature is the real guard; this only caps a flood of junk at the HMAC check.
    Rule("webhook", "POST", re.compile(r"^/api/payments/webhook$"), 3000, by_ip=True),
    # 50 requests/s per actor: only a runaway client gets here. AI support has its own
    # softer limit (support router): over it, answers fall back instead of failing.
    Rule("api", "*", re.compile(r"^/api/"), 3000),
]


def match(method: str, path: str) -> Rule | None:
    for rule in RULES:
        if rule.method in ("*", method) and rule.path.match(path):
            return rule
    return None


def _token(scope: Scope) -> str | None:
    for name, value in scope["headers"]:
        if name == b"authorization":
            scheme, _, credentials = value.decode("latin-1").partition(" ")
            return credentials if scheme.lower() == "bearer" else None
    query = scope.get("query_string", b"").decode("latin-1")
    found = re.search(r"(?:^|&)token=([^&]+)", query)  # SSE clients pass ?token=
    return found.group(1) if found else None


def identity(scope: Scope, rule: Rule) -> str:
    client = scope.get("client")
    ip = f"ip:{client[0] if client else 'unknown'}"
    if rule.by_ip:
        return ip
    token = _token(scope)
    if token:
        try:
            return f"actor:{decode_access_token(token).actor_id}"
        except Exception:
            return ip  # the request will be rejected as unauthenticated anyway
    return ip


async def hit(key: str) -> int:
    """Count this request in its window; returns the count including this one."""
    pipe = get_redis().pipeline(transaction=False)
    pipe.incr(key)
    pipe.expire(key, WINDOW_SECONDS, nx=True)
    count, _ = await pipe.execute()
    return cast(int, count)


class RateLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not get_settings().rate_limit_enabled:
            await self.app(scope, receive, send)
            return
        rule = match(scope["method"], scope["path"])
        if rule is None:
            await self.app(scope, receive, send)
            return

        window = int(time.time()) // WINDOW_SECONDS
        key = f"rl:{rule.bucket}:{identity(scope, rule)}:{window}"
        try:
            count = await hit(key)
        except RedisError:
            logger.warning("rate_limit_unavailable", extra={"bucket": rule.bucket})
            await self.app(scope, receive, send)
            return
        if count <= rule.per_minute:
            await self.app(scope, receive, send)
            return

        retry_after = (window + 1) * WINDOW_SECONDS - int(time.time())
        await metrics.incr(metrics.RATE_LIMITED)
        body = json.dumps(
            error_body(
                "RATE_LIMITED",
                "Too many requests; retry later.",
                {"bucket": rule.bucket, "limit_per_minute": rule.per_minute},
            )
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 429,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"retry-after", str(max(1, retry_after)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
