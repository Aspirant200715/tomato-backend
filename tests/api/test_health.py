import time

from app.integrations.redis import get_redis
from app.workers.tasks import HEARTBEAT_KEY


async def test_liveness(client):
    r = await client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


async def test_readiness_reports_stale_worker(client):
    r = await client.get("/health/ready")
    assert r.status_code == 503
    assert r.json()["checks"] == {"postgres": "ok", "redis": "ok", "worker": "stale"}


async def test_readiness_ok_with_fresh_worker_heartbeat(client):
    await get_redis().set(HEARTBEAT_KEY, int(time.time()))
    r = await client.get("/health/ready")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


async def test_unknown_route_uses_error_format(client):
    r = await client.get("/does-not-exist")
    assert r.status_code == 404
    assert r.json() == {"error": {"code": "NOT_FOUND", "message": "Not Found", "details": {}}}


async def test_wrong_method_uses_error_format(client):
    r = await client.post("/health")
    assert r.status_code == 405
    assert r.json()["error"]["code"] == "METHOD_NOT_ALLOWED"


async def test_request_id_is_echoed_or_generated(client):
    r = await client.get("/health", headers={"X-Request-ID": "abc-123"})
    assert r.headers["x-request-id"] == "abc-123"
    r = await client.get("/health", headers={"X-Request-ID": "bad id with spaces"})
    assert r.headers["x-request-id"] != "bad id with spaces"


async def test_openapi_docs_available(client):
    assert (await client.get("/docs")).status_code == 200
    assert (await client.get("/openapi.json")).json()["info"]["title"] == "Tomato Live"


async def test_root_redirects_to_docs(client):
    r = await client.get("/", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/docs"
