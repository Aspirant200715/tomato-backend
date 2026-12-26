import re
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response, status

from app.core.exceptions import AppError
from app.core.security import Principal, Role
from app.dependencies import CurrentPrincipal, Session, require_roles
from app.modules.orders import service
from app.modules.orders.schemas import OrderCreate, OrderOut, StatusUpdate

router = APIRouter(prefix="/api/orders", tags=["orders"])
_KEY = re.compile(r"^[\x21-\x7e]{1,255}$")  # printable ASCII, no spaces


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "Idempotent replay: the order created by the first request."}},
)
async def create_order(
    body: OrderCreate,
    response: Response,
    session: Session,
    principal: Annotated[Principal, Depends(require_roles(Role.CUSTOMER))],
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description="Required. Retrying with the same key and body returns the same order.",
        ),
    ] = None,
) -> OrderOut:
    if idempotency_key is None or not _KEY.match(idempotency_key):
        raise AppError(
            "Idempotency-Key header is required (1-255 printable characters).",
            code="IDEMPOTENCY_KEY_REQUIRED",
            status_code=400,
        )
    order, created = await service.create_order(session, principal, body, idempotency_key)
    if not created:
        response.status_code = status.HTTP_200_OK
        response.headers["Idempotent-Replayed"] = "true"
    return service.to_out(order)


@router.get("/{order_id}")
async def get_order(order_id: UUID, session: Session, principal: CurrentPrincipal) -> OrderOut:
    return service.to_out(await service.get_visible_order(session, order_id, principal))


@router.post("/{order_id}/status")
async def update_status(
    order_id: UUID, body: StatusUpdate, session: Session, principal: CurrentPrincipal
) -> OrderOut:
    order = await service.transition_order(session, order_id, body.status, principal, body.reason)
    return service.to_out(order)
