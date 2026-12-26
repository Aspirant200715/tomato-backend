from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import Conflict, Unauthorized
from app.core.security import (
    DUMMY_PASSWORD_HASH,
    Principal,
    Role,
    hash_password,
    verify_password,
)
from app.modules.auth.models import User
from app.modules.auth.schemas import RegisterRequest
from app.modules.restaurants.models import Restaurant
from app.modules.riders.models import Rider


async def actor_id_for(session: AsyncSession, user: User) -> UUID:
    role = Role(user.role)
    if role == Role.RIDER:
        rider_id = await session.scalar(select(Rider.id).where(Rider.user_id == user.id))
        assert rider_id is not None
        return rider_id
    if role == Role.RESTAURANT:
        restaurant_id = await session.scalar(
            select(Restaurant.id).where(Restaurant.user_id == user.id)
        )
        assert restaurant_id is not None
        return restaurant_id
    return user.id


async def register(session: AsyncSession, body: RegisterRequest) -> Principal:
    user = User(
        email=body.email,
        password_hash=await hash_password(body.password),
        role=body.role,
        name=body.name,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise Conflict("An account with this email already exists.", code="EMAIL_TAKEN") from exc

    actor_id = user.id
    if body.role == Role.RESTAURANT:
        assert body.location is not None
        restaurant = Restaurant(
            user_id=user.id,
            name=body.name,
            latitude=body.location.lat,
            longitude=body.location.lng,
        )
        session.add(restaurant)
        await session.flush()
        actor_id = restaurant.id
    elif body.role == Role.RIDER:
        rider = Rider(user_id=user.id, name=body.name, capacity=body.capacity)
        session.add(rider)
        await session.flush()
        actor_id = rider.id
    await session.commit()
    return Principal(user_id=user.id, role=Role(body.role), actor_id=actor_id)


async def login(session: AsyncSession, email: str, password: str) -> Principal:
    user = await session.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None:
        await verify_password(DUMMY_PASSWORD_HASH, password)
        raise Unauthorized("Email or password is incorrect.", code="INVALID_CREDENTIALS")
    if not await verify_password(user.password_hash, password):
        raise Unauthorized("Email or password is incorrect.", code="INVALID_CREDENTIALS")
    return Principal(
        user_id=user.id, role=Role(user.role), actor_id=await actor_id_for(session, user)
    )
