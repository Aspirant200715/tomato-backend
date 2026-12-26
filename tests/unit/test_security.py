from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest

from app.core.exceptions import Unauthorized
from app.core.security import (
    UNUSABLE_PASSWORD,
    Principal,
    Role,
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)


def _principal() -> Principal:
    return Principal(user_id=uuid4(), role=Role.RIDER, actor_id=uuid4())


def test_token_round_trip():
    p = _principal()
    assert decode_access_token(create_access_token(p)) == p


def test_expired_token_rejected():
    p = _principal()
    token = jwt.encode(
        {
            "sub": str(p.user_id),
            "role": p.role.value,
            "actor_id": str(p.actor_id),
            "exp": datetime.now(UTC) - timedelta(seconds=1),
        },
        "test-secret-key-0123456789abcdef-0123456789",
        algorithm="HS256",
    )
    with pytest.raises(Unauthorized) as exc:
        decode_access_token(token)
    assert exc.value.code == "TOKEN_EXPIRED"


@pytest.mark.parametrize(
    "token",
    [
        "not-a-jwt",
        jwt.encode(
            {"sub": "x", "role": "RIDER", "actor_id": "y", "exp": 9e9},
            "wrong-secret-0123456789abcdef-0123456789",
        ),
        # alg=none must never be accepted
        jwt.encode(
            {"sub": str(uuid4()), "role": "ADMIN", "actor_id": str(uuid4()), "exp": 9e9},
            None,
            algorithm="none",
        ),
    ],
)
def test_invalid_tokens_rejected(token):
    with pytest.raises(Unauthorized) as exc:
        decode_access_token(token)
    assert exc.value.code == "TOKEN_INVALID"


async def test_password_hashing():
    h = await hash_password("correct horse")
    assert h != "correct horse"
    assert await verify_password(h, "correct horse")
    assert not await verify_password(h, "wrong")
    assert not await verify_password(UNUSABLE_PASSWORD, "")
