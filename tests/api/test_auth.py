from tests.helpers import bearer


async def _register(client, **overrides):
    body = {"email": "Asha@Example.com", "password": "s3cret-pass", "name": "Asha"}
    body.update(overrides)
    return await client.post("/api/auth/register", json=body)


async def test_register_login_me(client):
    r = await _register(client)
    assert r.status_code == 201
    assert r.json()["role"] == "CUSTOMER"

    r = await client.post(
        "/api/auth/login", json={"email": "asha@example.com", "password": "s3cret-pass"}
    )
    assert r.status_code == 200
    token = r.json()["access_token"]

    me = (await client.get("/api/auth/me", headers=bearer(token))).json()
    assert me["role"] == "CUSTOMER"
    assert me["actor_id"] == me["user_id"]


async def test_rider_and_restaurant_actor_ids(client):
    rider = (await _register(client, email="r@x.io", role="RIDER", capacity=3)).json()
    assert rider["actor_id"] != rider["user_id"]
    rest = (
        await _register(
            client, email="k@x.io", role="RESTAURANT", location={"lat": 12.9, "lng": 77.6}
        )
    ).json()
    assert rest["role"] == "RESTAURANT"
    assert rest["actor_id"] != rest["user_id"]


async def test_duplicate_email_conflicts(client):
    await _register(client)
    r = await _register(client, email="asha@EXAMPLE.com")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "EMAIL_TAKEN"


async def test_wrong_password_and_unknown_email_look_identical(client):
    await _register(client)
    bad = await client.post(
        "/api/auth/login", json={"email": "asha@example.com", "password": "nope"}
    )
    unknown = await client.post(
        "/api/auth/login", json={"email": "who@example.com", "password": "x"}
    )
    assert bad.status_code == unknown.status_code == 401
    assert bad.json() == unknown.json()


async def test_admin_cannot_self_register(client):
    r = await _register(client, role="ADMIN")
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_restaurant_requires_location(client):
    r = await _register(client, role="RESTAURANT")
    assert r.status_code == 422


async def test_short_password_and_bad_email_rejected(client):
    assert (await _register(client, password="short")).status_code == 422
    assert (await _register(client, email="not-an-email")).status_code == 422


async def test_missing_and_invalid_tokens(client):
    r = await client.get("/api/auth/me")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "UNAUTHENTICATED"
    r = await client.get("/api/auth/me", headers=bearer("garbage"))
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "TOKEN_INVALID"


async def test_eval_actors_shape(client):
    r = await client.post(
        "/api/eval/actors",
        json={
            "riders": 3,
            "restaurants": 2,
            "customers": 4,
            "near": {"lat": 12.9716, "lng": 77.5946},
            "rider_capacity": 2,
        },
    )
    assert r.status_code == 201
    data = r.json()
    assert set(data) == {"riders", "restaurants", "customers"}
    assert (
        len(data["riders"]) == 3 and len(data["restaurants"]) == 2 and len(data["customers"]) == 4
    )
    assert set(data["riders"][0]) == {"id", "token", "capacity"}
    assert data["riders"][0]["capacity"] == 2
    assert set(data["restaurants"][0]) == {"id", "token"}
    me = (await client.get("/api/auth/me", headers=bearer(data["riders"][0]["token"]))).json()
    assert me["role"] == "RIDER" and me["actor_id"] == data["riders"][0]["id"]


async def test_eval_actors_disabled_returns_404(client, monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "enable_eval_actors", False)
    r = await client.post("/api/eval/actors", json={"riders": 1})
    assert r.status_code == 404
