"""Create the admin account and one demo login per role. Idempotent: existing emails are kept.

    SEED_ADMIN_PASSWORD=... SEED_DEMO_PASSWORD=... uv run python -m scripts.seed

On Railway, with both variables set on the api service:

    railway ssh --service api -- python -m scripts.seed

Passwords only come from the environment, never from the repository. The admin password
must stay private: admins can cancel any order.
"""

import asyncio
import os
import sys
from typing import Any

from sqlalchemy import select

from app.core.security import Role, hash_password
from app.database import SessionLocal
from app.modules.auth.models import User
from app.modules.auth.schemas import RegisterRequest
from app.modules.auth.service import register

ADMIN_EMAIL = "admin@tomato.demo"
DEMO: list[dict[str, Any]] = [
    {"email": "customer@tomato.demo", "name": "Demo Customer", "role": "CUSTOMER"},
    {
        "email": "restaurant@tomato.demo",
        "name": "Demo Restaurant",
        "role": "RESTAURANT",
        "location": {"lat": 12.9716, "lng": 77.5946},
    },
    {"email": "rider@tomato.demo", "name": "Demo Rider", "role": "RIDER", "capacity": 2},
]


async def seed(admin_password: str, demo_password: str) -> None:
    async with SessionLocal() as session:
        emails = [ADMIN_EMAIL, *(a["email"] for a in DEMO)]
        existing = set(await session.scalars(select(User.email).where(User.email.in_(emails))))
        if ADMIN_EMAIL not in existing:
            session.add(
                User(
                    email=ADMIN_EMAIL,
                    password_hash=await hash_password(admin_password),
                    role=Role.ADMIN,
                    name="Admin",
                )
            )
            await session.commit()
            print(f"created {ADMIN_EMAIL}")
        for account in DEMO:
            if account["email"] in existing:
                print(f"exists  {account['email']}")
                continue
            await register(session, RegisterRequest(**account, password=demo_password))
            print(f"created {account['email']}")


def main() -> None:
    admin, demo = (
        os.environ.get("SEED_ADMIN_PASSWORD", ""),
        os.environ.get("SEED_DEMO_PASSWORD", ""),
    )
    if len(admin) < 12 or len(demo) < 8:
        sys.exit("Set SEED_ADMIN_PASSWORD (12+ chars) and SEED_DEMO_PASSWORD (8+ chars).")
    asyncio.run(seed(admin, demo))


if __name__ == "__main__":
    main()
