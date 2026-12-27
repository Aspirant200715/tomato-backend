import json
import logging
from typing import Annotated

from fastapi import APIRouter, Header, Request
from pydantic import ValidationError

from app.config import get_settings
from app.core import metrics
from app.core.exceptions import AppError
from app.dependencies import Session
from app.modules.payments import signing
from app.modules.payments.service import WebhookEvent, WebhookResult, process_event

router = APIRouter(prefix="/api/payments", tags=["payments"])
logger = logging.getLogger("app.payments")
MAX_BODY_BYTES = 64 * 1024

_EXAMPLE = {
    "id": "evt_123",
    "type": "payment.succeeded",
    "data": {"order_id": "00000000-0000-0000-0000-000000000000", "amount": 24000},
}


@router.post(
    "/webhook",
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"example": _EXAMPLE}},
            "description": (
                'Signed with X-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>'
            ),
        }
    },
    responses={
        401: {"description": "Missing, invalid or expired signature."},
        404: {"description": "Unknown order."},
        422: {"description": "Invalid payload or amount mismatch."},
    },
)
async def payment_webhook(
    request: Request,
    session: Session,
    x_signature: Annotated[str | None, Header(alias="X-Signature")] = None,
) -> WebhookResult:
    """Mock payment provider webhook. Duplicate event ids return 200 with status=duplicate."""
    raw = await request.body()  # exact bytes; read once, verified before any parsing
    if len(raw) > MAX_BODY_BYTES:
        raise AppError("Webhook body is too large.", code="PAYLOAD_TOO_LARGE", status_code=413)

    settings = get_settings()
    try:
        signing.verify(
            x_signature,
            raw,
            settings.payment_webhook_secret.get_secret_value(),
            settings.webhook_tolerance_seconds,
        )
    except AppError as exc:
        logger.warning("webhook_rejected", extra={"reason": exc.code})
        await metrics.incr(metrics.WEBHOOK_REJECTED)
        raise

    try:
        payload = json.loads(raw)
        event = WebhookEvent.model_validate(payload)
    except (ValueError, ValidationError) as exc:
        details = (
            {"errors": exc.errors(include_context=False)}
            if isinstance(exc, ValidationError)
            else {}
        )
        raise AppError(
            "Webhook payload is invalid.", code="INVALID_PAYLOAD", status_code=422, details=details
        ) from exc
    result = await process_event(session, event, payload)
    if result.status == "duplicate":
        await metrics.incr(metrics.WEBHOOK_DUPLICATE)
    return result
