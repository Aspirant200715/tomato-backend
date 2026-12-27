from collections.abc import AsyncIterator
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core import metrics
from app.core.exceptions import Forbidden, Unauthorized
from app.core.security import Principal, Role, decode_access_token
from app.dependencies import CurrentPrincipal, Session
from app.integrations.redis import get_redis
from app.modules.orders.service import get_visible_order
from app.modules.tracking import service

router = APIRouter(prefix="/api/orders", tags=["tracking"])
_bearer = HTTPBearer(auto_error=False)
TRACKERS = frozenset({Role.CUSTOMER, Role.ADMIN})


async def tracking_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    token: Annotated[
        str | None, Query(description="Alternative to the Authorization header (EventSource).")
    ] = None,
) -> Principal:
    raw = credentials.credentials if credentials else token
    if not raw:
        raise Unauthorized()
    return decode_access_token(raw)


async def _counted(frames: AsyncIterator[str]) -> AsyncIterator[str]:
    await metrics.incr(metrics.SSE_OPENED)
    await metrics.incr(metrics.SSE_ACTIVE)
    try:
        async for frame in frames:
            yield frame
    finally:
        await metrics.incr(metrics.SSE_ACTIVE, -1)


async def _authorise(session: Session, order_id: UUID, principal: Principal) -> None:
    await get_visible_order(session, order_id, principal)  # 404 for unrelated callers
    if principal.role not in TRACKERS:
        raise Forbidden("Only the customer can track this order.", code="TRACKING_FORBIDDEN")


@router.get(
    "/{order_id}/track",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": (
                "SSE stream. Events: `snapshot` (full state), `location` {lat, lng, observed_at}, "
                "`eta` {eta_minutes, method, remaining_km, stale_location, reason}, `status` "
                "{status, dispatch_status, rider_id}; `: heartbeat` comments every 15 s. "
                "Send `Last-Event-ID` to resume. The stream ends after DELIVERED or CANCELLED."
            ),
        }
    },
)
async def track(
    order_id: UUID,
    request: Request,
    session: Session,
    principal: Annotated[Principal, Depends(tracking_principal)],
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    last_event_id_query: Annotated[str | None, Query(alias="last_event_id")] = None,
) -> StreamingResponse:
    await _authorise(session, order_id, principal)
    await session.close()  # do not hold a DB connection for the life of the stream
    return StreamingResponse(
        _counted(
            service.event_stream(
                get_redis(), order_id, last_event_id or last_event_id_query, request.is_disconnected
            )
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # proxies must not buffer the stream
            "Connection": "keep-alive",
        },
    )


@router.get("/{order_id}/tracking")
async def tracking_snapshot(
    order_id: UUID, session: Session, principal: CurrentPrincipal
) -> dict[str, Any]:
    """The same state as the SSE `snapshot` event, as plain JSON."""
    await _authorise(session, order_id, principal)
    order = await get_visible_order(session, order_id, principal)
    return await service.build_snapshot(session, get_redis(), order)
