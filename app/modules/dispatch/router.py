from uuid import UUID

from fastapi import APIRouter
from pydantic import BaseModel

from app.dependencies import CurrentPrincipal, Session
from app.integrations.redis import get_redis
from app.modules.dispatch import service

router = APIRouter(prefix="/api/riders", tags=["dispatch"])


class OfferItem(BaseModel):
    offer_id: UUID
    order_id: UUID


class OffersResponse(BaseModel):
    offers: list[OfferItem]


class AcceptResponse(BaseModel):
    status: str = "ACCEPTED"
    offer_id: UUID
    order_id: UUID
    rider_id: UUID
    assignment_id: UUID


class DeclineResponse(BaseModel):
    status: str = "DECLINED"
    offer_id: UUID
    order_id: UUID


@router.get("/{rider_id}/offers")
async def list_offers(
    rider_id: UUID, session: Session, principal: CurrentPrincipal
) -> OffersResponse:
    """The rider's live offers (pending and not yet expired)."""
    offers = await service.list_offers(session, principal, rider_id)
    return OffersResponse(offers=[OfferItem(offer_id=o.id, order_id=o.order_id) for o in offers])


@router.post("/{rider_id}/offers/{offer_id}/accept")
async def accept_offer(
    rider_id: UUID, offer_id: UUID, session: Session, principal: CurrentPrincipal
) -> AcceptResponse:
    """Atomic: at most one rider per order, never above capacity, never after expiry."""
    a = await service.accept_offer(session, get_redis(), principal, rider_id, offer_id)
    return AcceptResponse(
        offer_id=offer_id, order_id=a.order_id, rider_id=a.rider_id, assignment_id=a.id
    )


@router.post("/{rider_id}/offers/{offer_id}/decline")
async def decline_offer(
    rider_id: UUID, offer_id: UUID, session: Session, principal: CurrentPrincipal
) -> DeclineResponse:
    offer = await service.decline_offer(session, principal, rider_id, offer_id)
    return DeclineResponse(offer_id=offer.id, order_id=offer.order_id)
