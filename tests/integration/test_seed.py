from scripts.seed import ADMIN_EMAIL, DEMO, seed
from tests.helpers import bearer


async def test_seed_is_idempotent_and_every_login_works(client):
    await seed("admin-password-123", "demo-password")
    await seed("other-admin-password", "other-demo-password")  # second run changes nothing

    logins = [(ADMIN_EMAIL, "admin-password-123", "ADMIN")] + [
        (a["email"], "demo-password", a["role"]) for a in DEMO
    ]
    for email, password, role in logins:
        r = await client.post("/api/auth/login", json={"email": email, "password": password})
        assert r.status_code == 200, (email, r.text)
        me = await client.get("/api/auth/me", headers=bearer(r.json()["access_token"]))
        assert me.json()["role"] == role
