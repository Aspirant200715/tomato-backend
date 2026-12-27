import time
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from redis.exceptions import RedisError
from sqlalchemy import select

from app.config import get_settings
from app.core import metrics, rate_limit
from app.core.exceptions import Forbidden
from app.core.security import Principal, Role
from app.dependencies import CurrentPrincipal, Session, require_roles
from app.integrations.redis import get_redis
from app.modules.orders.models import Order
from app.modules.orders.service import get_visible_order
from app.modules.support import agent
from app.modules.support.delays import classify
from app.modules.support.tools import gather_facts

router = APIRouter(prefix="/api/support", tags=["support"])
# Per caller, per minute. The provider's free tier allows about 10 requests a minute per
# model and one answer takes 2-3, so this keeps one chatty user from starving everyone.
LLM_ANSWERS_PER_MINUTE = 6


async def _llm_allowed(principal: Principal) -> bool:
    if not get_settings().rate_limit_enabled:
        return True
    window = int(time.time()) // rate_limit.WINDOW_SECONDS
    try:
        count = await rate_limit.hit(f"rl:support_llm:actor:{principal.actor_id}:{window}")
    except RedisError:
        return True
    return count <= LLM_ANSWERS_PER_MINUTE


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    order_id: UUID = Field(validation_alias=AliasChoices("order_id", "orderId"))
    question: str = Field(
        min_length=1, max_length=500, validation_alias=AliasChoices("question", "message", "query")
    )


class AskResponse(BaseModel):
    order_id: UUID
    question: str
    answer: str
    source: str = Field(description="'llm' (grounded and checked) or 'fallback' (deterministic).")
    fallback_reason: str | None
    tools_used: list[str]
    delay: dict[str, Any]
    facts: dict[str, Any]


@router.post("/ask")
async def ask(body: AskRequest, session: Session, principal: CurrentPrincipal) -> AskResponse:
    """Answers questions such as "where is my order?" and "why is it late?" from real data."""
    order = await get_visible_order(session, body.order_id, principal)  # 404 if not theirs
    if principal.role not in (Role.CUSTOMER, Role.ADMIN):
        raise Forbidden(
            "Support answers are for the customer's own orders.", code="SUPPORT_FORBIDDEN"
        )
    facts = await gather_facts(session, get_redis(), order)
    result, delay = await agent.answer(
        body.question, facts, llm_allowed=await _llm_allowed(principal)
    )
    await metrics.incr(metrics.SUPPORT_LLM if result.source == "llm" else metrics.SUPPORT_FALLBACK)
    return AskResponse(
        order_id=order.id,
        question=body.question,
        answer=result.answer,
        source=result.source,
        fallback_reason=result.fallback_reason,
        tools_used=result.tools_used,
        delay=delay.as_dict(),
        facts={
            "status": order.status,
            "dispatch_status": order.dispatch_status,
            "rider": facts.get_assigned_rider(),
            "location": facts.get_latest_rider_location(),
            "eta": facts.get_eta(),
        },
    )


@router.get("/delays")
async def delays(
    session: Session,
    _: Annotated[Principal, Depends(require_roles(Role.ADMIN))],
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> dict[str, Any]:
    """Ops view: delay classification for every active order (admin only)."""
    orders = list(
        await session.scalars(
            select(Order)
            .where(Order.status.not_in(["DELIVERED", "CANCELLED"]))
            .order_by(Order.created_at)
            .limit(limit)
        )
    )
    redis = get_redis()
    rows = []
    for order in orders:
        classification = classify(await gather_facts(session, redis, order))
        rows.append({"order_id": str(order.id), "status": order.status, **classification.as_dict()})
    summary: dict[str, int] = {}
    for row in rows:
        summary[row["primary"]] = summary.get(row["primary"], 0) + 1
    return {"summary": summary, "orders": rows}
