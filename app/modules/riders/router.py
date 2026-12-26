from uuid import UUID

from fastapi import APIRouter

from app.dependencies import CurrentPrincipal, Session
from app.integrations.redis import get_redis
from app.modules.riders import service
from app.modules.riders.schemas import LocationAck, LocationPing

router = APIRouter(prefix="/api/riders", tags=["riders"])


@router.post("/{rider_id}/location")
async def post_location(
    rider_id: UUID, ping: LocationPing, session: Session, principal: CurrentPrincipal
) -> LocationAck:
    """Rider GPS ping (about every 5 s). Writes Redis only; a rider silent for 60 s is offline."""
    return await service.ingest_ping(session, get_redis(), principal, rider_id, ping)
