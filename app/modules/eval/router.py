import math
import random
from uuid import UUID, uuid4

from fastapi import APIRouter, status
from pydantic import BaseModel, ConfigDict, Field

from app.config import get_settings
from app.core.exceptions import NotFound
from app.core.security import UNUSABLE_PASSWORD, Principal, Role, create_access_token
from app.dependencies import Session
from app.integrations.redis import get_redis
from app.modules.auth.models import User
from app.modules.orders.schemas import GeoPoint
from app.modules.restaurants.models import Restaurant
from app.modules.riders import locations
from app.modules.riders.models import Rider, RiderStatus

router = APIRouter(prefix="/api/eval", tags=["evaluation"])
SPREAD_KM = 1.0
RIDER_SPREAD_KM = 1.5
_rng = random.SystemRandom()


class EvalActorsRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    riders: int = Field(default=0, ge=0, le=500)
    restaurants: int = Field(default=0, ge=0, le=100)
    customers: int = Field(default=0, ge=0, le=1000)
    near: GeoPoint = Field(default_factory=lambda: GeoPoint(lat=12.9716, lng=77.5946))
    rider_capacity: int = Field(default=2, ge=1, le=10)


class EvalRider(BaseModel):
    id: str
    token: str
    capacity: int


class EvalActor(BaseModel):
    id: str
    token: str


class EvalActorsResponse(BaseModel):
    riders: list[EvalRider]
    restaurants: list[EvalActor]
    customers: list[EvalActor]


def jitter(point: GeoPoint, max_km: float) -> GeoPoint:
    """Uniform random point within max_km of `point`."""
    r = max_km * math.sqrt(_rng.random())
    theta = _rng.uniform(0, 2 * math.pi)
    dlat = (r * math.cos(theta)) / 111.32
    dlng = (r * math.sin(theta)) / (111.32 * max(math.cos(math.radians(point.lat)), 1e-6))
    return GeoPoint(
        lat=max(-90.0, min(90.0, point.lat + dlat)),
        lng=((point.lng + dlng + 180) % 360) - 180,
    )


def _user(role: Role, label: str) -> User:
    tag = uuid4().hex[:12]
    return User(
        email=f"eval-{role.lower()}-{tag}@eval.tomato.local",
        password_hash=UNUSABLE_PASSWORD,  # token-only accounts
        role=role,
        name=f"Eval {label} {tag[:6]}",
    )


@router.post(
    "/actors",
    status_code=status.HTTP_201_CREATED,
    include_in_schema=get_settings().enable_eval_actors,
)
async def create_actors(body: EvalActorsRequest, session: Session) -> EvalActorsResponse:
    """Evaluator fixture: creates real persisted actors and returns valid role tokens.

    Disabled (404) unless ENABLE_EVAL_ACTORS=true.
    """
    if not get_settings().enable_eval_actors:
        raise NotFound()

    customers = [_user(Role.CUSTOMER, "Customer") for _ in range(body.customers)]
    restaurant_users = [_user(Role.RESTAURANT, "Restaurant") for _ in range(body.restaurants)]
    rider_users = [_user(Role.RIDER, "Rider") for _ in range(body.riders)]
    session.add_all(customers + restaurant_users + rider_users)
    await session.flush()

    restaurants = []
    for u in restaurant_users:
        spot = jitter(body.near, SPREAD_KM)
        restaurants.append(
            Restaurant(user_id=u.id, name=u.name, latitude=spot.lat, longitude=spot.lng)
        )
    riders = [
        Rider(user_id=u.id, name=u.name, capacity=body.rider_capacity, status=RiderStatus.ONLINE)
        for u in rider_users
    ]
    session.add_all(restaurants + riders)
    await session.flush()
    await session.commit()
    # Initial positions near `near`, so riders are dispatchable before their first ping.
    # They go offline after RIDER_OFFLINE_SECONDS unless they start pinging.
    for rider in riders:
        spot = jitter(body.near, RIDER_SPREAD_KM)
        await locations.record_ping(get_redis(), rider.id, spot.lat, spot.lng)

    def token(user: User, role: Role, actor_id: UUID) -> str:
        return create_access_token(Principal(user_id=user.id, role=role, actor_id=actor_id))

    return EvalActorsResponse(
        riders=[
            EvalRider(id=str(r.id), token=token(u, Role.RIDER, r.id), capacity=r.capacity)
            for u, r in zip(rider_users, riders, strict=True)
        ],
        restaurants=[
            EvalActor(id=str(r.id), token=token(u, Role.RESTAURANT, r.id))
            for u, r in zip(restaurant_users, restaurants, strict=True)
        ],
        customers=[EvalActor(id=str(u.id), token=token(u, Role.CUSTOMER, u.id)) for u in customers],
    )
