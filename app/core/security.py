import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from app.config import get_settings
from app.core.exceptions import Unauthorized


class Role(StrEnum):
    CUSTOMER = "CUSTOMER"
    RESTAURANT = "RESTAURANT"
    RIDER = "RIDER"
    ADMIN = "ADMIN"


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated caller. actor_id is the domain id used in URLs:
    rider id for riders, restaurant id for restaurants, user id otherwise."""

    user_id: UUID
    role: Role
    actor_id: UUID


_hasher = PasswordHasher()
# Stored for accounts that must never log in with a password (evaluator fixtures).
UNUSABLE_PASSWORD = "!"  # noqa: S105
# Verified against when an email is unknown, so login timing does not reveal which emails exist.
DUMMY_PASSWORD_HASH = _hasher.hash("timing-equaliser")


async def hash_password(password: str) -> str:
    # argon2 is deliberately CPU-heavy; keep it off the event loop.
    return await asyncio.to_thread(_hasher.hash, password)


async def verify_password(password_hash: str, password: str) -> bool:
    if password_hash == UNUSABLE_PASSWORD:
        return False
    try:
        return await asyncio.to_thread(_hasher.verify, password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def create_access_token(principal: Principal) -> str:
    settings = get_settings()
    now = datetime.now(UTC)
    claims = {
        "sub": str(principal.user_id),
        "role": principal.role.value,
        "actor_id": str(principal.actor_id),
        "iat": now,
        "exp": now + timedelta(minutes=settings.access_token_ttl_minutes),
    }
    return jwt.encode(
        claims, settings.secret_key.get_secret_value(), algorithm=settings.jwt_algorithm
    )


def decode_access_token(token: str) -> Principal:
    settings = get_settings()
    try:
        claims = jwt.decode(
            token,
            settings.secret_key.get_secret_value(),
            algorithms=[settings.jwt_algorithm],  # pinned: never trust the token's own alg
            options={"require": ["sub", "role", "actor_id", "exp"]},
        )
        return Principal(
            user_id=UUID(claims["sub"]),
            role=Role(claims["role"]),
            actor_id=UUID(claims["actor_id"]),
        )
    except jwt.ExpiredSignatureError as exc:
        raise Unauthorized("Token has expired.", code="TOKEN_EXPIRED") from exc
    except (jwt.PyJWTError, ValueError, KeyError) as exc:
        raise Unauthorized("Token is invalid.", code="TOKEN_INVALID") from exc
