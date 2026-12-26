"""Minimal OpenAI-compatible chat client (Groq). No SDK: one POST, explicit timeout.

LLM_MODEL may list several models (comma-separated). Each has its own provider quota, so a
rate-limited model is skipped until its retry-after time and the next one is used.
"""

import logging
import time
from typing import Any

import httpx

from app.config import get_settings

DEFAULT_MODELS = "openai/gpt-oss-120b,openai/gpt-oss-20b,qwen/qwen3.8-27b"
logger = logging.getLogger("app.llm")
_cooldown_until: dict[str, float] = {}  # per process; a hint only, never correctness


class LLMUnavailable(Exception):
    """Any failure to get a usable completion: not configured, timeout, HTTP or shape error."""


class ToolUseFailed(LLMUnavailable):
    """tool_choice=required but the model produced no tool call (provider returns 400)."""


def configured() -> bool:
    return bool(get_settings().llm_api_key.get_secret_value())


def models() -> list[str]:
    return [m.strip() for m in (get_settings().llm_model or DEFAULT_MODELS).split(",") if m.strip()]


def _retry_after(response: httpx.Response) -> float:
    try:
        return min(float(response.headers.get("retry-after", "10")), 120.0)
    except ValueError:
        return 10.0


async def _call(
    client: httpx.AsyncClient,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    tool_choice: str,
) -> httpx.Response:
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "tools": tools,
        "tool_choice": tool_choice,
        "temperature": 0,
        "max_tokens": 1024,  # reasoning models spend part of the budget thinking
    }
    if "gpt-oss" in model:
        payload["reasoning_effort"] = "low"  # support answers need speed, not deep reasoning
    settings = get_settings()
    return await client.post(
        f"{settings.llm_base_url.rstrip('/')}/chat/completions",
        headers={"Authorization": f"Bearer {settings.llm_api_key.get_secret_value()}"},
        json=payload,
    )


async def chat(
    messages: list[dict[str, Any]], tools: list[dict[str, Any]], tool_choice: str = "auto"
) -> dict[str, Any]:
    """Return the assistant message ({"content", "tool_calls"}) or raise LLMUnavailable."""
    if not configured():
        raise LLMUnavailable("llm_not_configured")
    now = time.monotonic()
    candidates = [m for m in models() if _cooldown_until.get(m, 0) <= now] or models()[:1]
    async with httpx.AsyncClient(timeout=get_settings().llm_timeout_seconds) as client:
        for model in candidates:
            try:
                response = await _call(client, model, messages, tools, tool_choice)
            except httpx.TimeoutException as exc:
                raise LLMUnavailable("llm_timeout") from exc
            except httpx.HTTPError as exc:
                raise LLMUnavailable("llm_unreachable") from exc
            if response.status_code == 429:
                _cooldown_until[model] = time.monotonic() + _retry_after(response)
                logger.warning("llm_rate_limited", extra={"model": model})
                continue
            if response.status_code == 400 and '"tool_use_failed"' in response.text:
                raise ToolUseFailed("llm_tool_use_failed")
            if response.status_code != 200:
                # Provider error details go to logs only, never into the API response.
                logger.warning(
                    "llm_http_error",
                    extra={
                        "status": response.status_code,
                        "body": response.text[:500],
                        "model": model,
                    },
                )
                raise LLMUnavailable(f"llm_http_{response.status_code}")
            try:
                message: dict[str, Any] = response.json()["choices"][0]["message"]
            except (KeyError, IndexError, ValueError) as exc:
                raise LLMUnavailable("llm_bad_response") from exc
            return message
    raise LLMUnavailable("llm_rate_limited")
