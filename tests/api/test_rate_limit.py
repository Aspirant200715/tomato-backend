import pytest

from app.config import get_settings
from app.core import rate_limit
from tests.helpers import bearer, make_actors


@pytest.fixture
def limits_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)


@pytest.fixture
def small_limits(monkeypatch, limits_on):
    rules = [rate_limit.Rule("api", "*", rate_limit.re.compile(r"^/api/"), 3)]
    monkeypatch.setattr(rate_limit, "RULES", rules)


async def test_limit_is_per_actor_with_retry_after(client, small_limits):
    actors = await make_actors(client, customers=2, restaurants=0)
    a, b = (bearer(c["token"]) for c in actors["customers"])
    codes = [(await client.get("/api/auth/me", headers=a)).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]

    r = await client.get("/api/auth/me", headers=a)
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "RATE_LIMITED"
    assert r.json()["error"]["details"] == {"bucket": "api", "limit_per_minute": 3}
    assert 1 <= int(r.headers["retry-after"]) <= 60
    assert "x-request-id" in r.headers  # still passes through the request middleware

    assert (await client.get("/api/auth/me", headers=b)).status_code == 200  # other actor


async def test_anonymous_requests_are_limited_per_ip(client, small_limits):
    codes = [(await client.get("/api/auth/me")).status_code for _ in range(4)]
    assert codes == [401, 401, 401, 429]


async def test_health_and_docs_are_never_limited(client, small_limits):
    for _ in range(5):
        assert (await client.get("/health")).status_code == 200
        assert (await client.get("/openapi.json")).status_code == 200


async def test_redis_failure_fails_open(client, small_limits, monkeypatch):
    from redis.exceptions import ConnectionError as RedisConnectionError

    async def broken(key):
        raise RedisConnectionError("down")

    monkeypatch.setattr(rate_limit, "hit", broken)
    for _ in range(5):
        assert (await client.get("/health/ready")).status_code in (200, 503)
        assert (await client.get("/api/auth/me")).status_code == 401  # served, not 429


def test_rule_matching():
    assert rate_limit.match("POST", "/api/auth/login").bucket == "auth"
    assert rate_limit.match("POST", "/api/payments/webhook").bucket == "webhook"
    assert rate_limit.match("POST", "/api/support/ask").bucket == "api"
    assert rate_limit.match("GET", "/api/riders/x/offers").bucket == "api"
    assert rate_limit.match("GET", "/health") is None
    assert rate_limit.match("GET", "/docs") is None


def test_evaluator_load_fits_under_the_default_limits():
    """100 riders polling every second and pinging every 5 s; 300 orders, one IP."""
    per_rider_per_minute = 60 + 12 + 4  # polls, pings, accept/pickup/deliver bursts
    assert per_rider_per_minute < rate_limit.match("GET", "/api/riders/x/offers").per_minute
    webhooks_per_minute = 300 / 2 * 1.2  # all from one provider IP, with replays
    assert webhooks_per_minute < rate_limit.match("POST", "/api/payments/webhook").per_minute
