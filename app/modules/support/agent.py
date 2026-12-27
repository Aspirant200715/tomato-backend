"""Answer a customer's question about one authorised order.

The backend is the source of truth: the LLM only phrases facts it fetched through tools.
Every LLM answer is checked against those facts; on timeout, error, no tool use or a
contradicting claim, a deterministic answer built from the same facts is returned instead.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from app.integrations import llm
from app.modules.support.delays import Classification, DelayReason, classify
from app.modules.support.tools import TOOL_SCHEMAS, OrderFacts, tool_call_allowed

logger = logging.getLogger("app.support")
MAX_TOOL_ROUNDS = 3

SYSTEM_PROMPT = """You are Tomato's order support assistant.
Rules:
- Answer ONLY from the results of the tools. Call the tools you need before answering.
- Never guess or invent an order status, rider, location or time.
- If no rider is assigned, say clearly that no rider is assigned yet.
  Never imply a rider is on the way.
- If the rider location is stale or unavailable, say so.
- Delivery times are approximate straight-line estimates; say "about". If a rider is
  assigned, check get_eta and give the estimate. Never quote raw coordinates.
- Use the delay classification you are given to explain lateness.
- Be brief (2-4 sentences), friendly and plain. Do not mention tools or internal ids.
- Only discuss this order. For unrelated questions, politely say you can only help with
  this order, and do not describe the order."""

_DELAY_TEXT = {
    DelayReason.PREPARATION_DELAY: "the restaurant is taking longer than usual",
    DelayReason.NO_RIDER_AVAILABLE: (
        "no delivery partner is available near the restaurant right now"
    ),
    DelayReason.OFFER_TIMEOUTS: "several delivery partners did not accept the order in time",
    DelayReason.STALE_RIDER_LOCATION: (
        "we have not received a fresh location from your rider recently"
    ),
    DelayReason.ROUTE_DELAY: "the delivery is taking longer than expected on the road",
}

_STATUS_TEXT = {
    "PLACED": "has been placed and is waiting for the restaurant to accept it",
    "ACCEPTED": "has been accepted and is being prepared",
    "READY": "is ready at the restaurant",
    "PICKED_UP": "has been picked up and is on its way",
    "DELIVERED": "has been delivered",
    "CANCELLED": "has been cancelled",
}


@dataclass
class SupportAnswer:
    answer: str
    source: str  # "llm" or "fallback"
    tools_used: list[str] = field(default_factory=list)
    fallback_reason: str | None = None


def deterministic_answer(facts: OrderFacts, delay: Classification) -> str:
    order = facts.order
    parts = [f"Your order {_STATUS_TEXT.get(order.status, f'is {order.status}')}."]
    if order.status == "PLACED" and order.payment_status != "PAID":
        parts.append("We have not received a successful payment for it yet.")

    if order.status not in ("DELIVERED", "CANCELLED"):
        rider = facts.snapshot["rider"]
        if rider is None:
            if order.status == "READY":
                parts.append("No rider has been assigned yet; we are still looking for one.")
        else:
            location = rider["location"]
            if location is None:
                parts.append(
                    f"{rider['name']} is your rider, but their location is not available right now."
                )
            elif not location["fresh"]:
                minutes = max(1, round(location["age_seconds"] / 60))
                parts.append(
                    f"{rider['name']} is your rider; their last location update was about "
                    f"{minutes} minute(s) ago, so it may be out of date."
                )
            else:
                parts.append(f"{rider['name']} is your rider and is sharing a live location.")
        eta = facts.snapshot["eta"]
        if eta["eta_minutes"] is not None:
            parts.append(
                f"Estimated arrival in about {eta['eta_minutes']} minute(s) (approximate)."
            )

    if delay.primary != DelayReason.ON_TIME:
        parts.append(f"The delay is because {_DELAY_TEXT[delay.primary]}.")
    return " ".join(parts)


# ---------- grounding guard ----------

_CLAIMS = {
    "DELIVERED": re.compile(
        r"\b(has been|was|is) delivered\b|\bdelivered\b(?! (soon|shortly|in))", re.I
    ),
    "CANCELLED": re.compile(r"\bcancel(l)?ed\b", re.I),
    "PICKED_UP": re.compile(r"\bpicked up\b|\bon (its|the|their) way\b|\ben route\b", re.I),
}
_MINUTES = re.compile(r"\b(\d{1,3})\s*(?:-|to)?\s*(?:\d{1,3}\s*)?min", re.I)


def contradiction(answer: str, facts: OrderFacts) -> str | None:
    """Return why the answer contradicts the facts, or None if it is consistent."""
    answer = answer.replace("\u2019", "'")  # models often use curly apostrophes (U+2019 in isn't)
    status = facts.order.status
    for claimed, pattern in _CLAIMS.items():
        if pattern.search(answer) and status != claimed:
            # "not delivered yet" / "not cancelled" are fine; a bare claim is not.
            negated = re.search(
                r"(?:\bnot\b|n't\b|\bno\b|\bnever\b|\byet to be\b)[^.]{0,40}(?:"
                + pattern.pattern
                + ")",
                answer,
                re.I,
            )
            if not negated:
                return f"claims {claimed} while status is {status}"
    rider = facts.snapshot["rider"]
    if rider is None and re.search(r"\b(your|the) rider (is|has)\b(?! not)", answer, re.I):
        return "mentions a rider while none is assigned"
    eta = facts.snapshot["eta"]["eta_minutes"]
    for match in _MINUTES.finditer(answer):
        minutes = int(match.group(1))
        if eta is None or abs(minutes - eta) > max(2, eta * 0.25):
            return f"states {minutes} minutes while the estimate is {eta}"
    return None


_ORDER_FACT_WORDS = re.compile(
    r"\b(deliver|picked|pick up|ready|cancel|prepar|rider|minute|eta|arriv|on (its|the) way|"
    r"restaurant|paid|payment|assigned)",
    re.I,
)


def is_scope_decline(answer: str) -> bool:
    """A no-tool answer is acceptable only if it states nothing about the order."""
    return not _ORDER_FACT_WORDS.search(answer)


# ---------- LLM loop ----------


async def _llm_answer(question: str, facts: OrderFacts, delay: Classification) -> SupportAnswer:
    order_id = facts.order.id
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Order id: {order_id}\n"
                "Delay classification (computed by the backend): "
                f"{json.dumps(delay.as_dict(), default=str)}\n"
                f"Customer question: {question}"
            ),
        },
    ]
    used: list[str] = []
    reprompted = False
    for round_no in range(MAX_TOOL_ROUNDS + 2):
        # First turn should read real data; if the model refuses to call a tool (e.g. an
        # off-topic question), retry that turn with auto and judge the answer below.
        try:
            message = await llm.chat(
                messages, TOOL_SCHEMAS, "required" if round_no == 0 else "auto"
            )
        except llm.ToolUseFailed:
            message = await llm.chat(messages, TOOL_SCHEMAS, "auto")
        calls = message.get("tool_calls") or []
        if not calls:
            content = (message.get("content") or "").strip()
            if not used:
                if content and is_scope_decline(content):
                    return SupportAnswer(content, "llm", used)
                if not reprompted:
                    # One nudge: answering about the order without reading it is not allowed.
                    reprompted = True
                    messages.append({"role": "assistant", "content": content})
                    messages.append(
                        {
                            "role": "user",
                            "content": "Check the order with the tools before answering.",
                        }
                    )
                    continue
                raise _Reject("answered without calling any tool")
            if not content:
                raise _Reject("empty answer")
            if reason := contradiction(content, facts):
                logger.warning(
                    "support_answer_rejected",
                    extra={"order_id": str(order_id), "reason": reason, "answer": content[:300]},
                )
                raise _Reject(reason)
            return SupportAnswer(content, "llm", used)
        messages.append(
            {"role": "assistant", "content": message.get("content") or "", "tool_calls": calls}
        )
        for call in calls:
            name = call.get("function", {}).get("name", "")
            try:
                args = json.loads(call.get("function", {}).get("arguments") or "{}")
            except ValueError:
                args = {}
            result = (
                facts.call(name)
                if tool_call_allowed(args, order_id)
                else {
                    "error": "not_authorized",
                    "detail": "Only the customer's own order can be read.",
                }
            )
            used.append(name)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id", name),
                    "content": json.dumps(result, default=str),
                }
            )
    raise _Reject("too many tool rounds")


class _Reject(Exception):
    pass


async def answer(
    question: str, facts: OrderFacts, llm_allowed: bool = True
) -> tuple[SupportAnswer, Classification]:
    delay = classify(facts)
    if not llm_allowed:  # the caller is over the LLM quota: still a correct answer
        return SupportAnswer(
            deterministic_answer(facts, delay), "fallback", [], "rate_limited"
        ), delay
    if not llm.configured():
        return SupportAnswer(
            deterministic_answer(facts, delay), "fallback", [], "llm_not_configured"
        ), delay
    try:
        return await _llm_answer(question, facts, delay), delay
    except (llm.LLMUnavailable, _Reject) as exc:
        reason = str(exc) or type(exc).__name__
        logger.warning(
            "support_fallback", extra={"order_id": str(facts.order.id), "reason": reason}
        )
        return SupportAnswer(deterministic_answer(facts, delay), "fallback", [], reason), delay
