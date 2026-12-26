import httpx
import pytest
from pydantic import SecretStr

from app.config import get_settings
from app.integrations import llm


@pytest.fixture
def configured(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "llm_api_key", SecretStr("k"))
    monkeypatch.setattr(s, "llm_model", "model-a,model-b")
    monkeypatch.setattr(llm, "_cooldown_until", {})


REAL_CLIENT = httpx.AsyncClient


def _mock(monkeypatch, handler):
    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return REAL_CLIENT(*args, **kwargs)

    monkeypatch.setattr(llm.httpx, "AsyncClient", factory)


OK = {"choices": [{"message": {"content": "hi", "tool_calls": None}}]}


async def test_rate_limited_model_falls_through_to_next(configured, monkeypatch):
    seen = []

    def handler(request):
        model = __import__("json").loads(request.content)["model"]
        seen.append(model)
        if model == "model-a":
            return httpx.Response(429, headers={"retry-after": "30"}, json={"error": {}})
        return httpx.Response(200, json=OK)

    _mock(monkeypatch, handler)
    assert (await llm.chat([], []))["content"] == "hi"
    assert (await llm.chat([], []))["content"] == "hi"
    assert seen == ["model-a", "model-b", "model-b"]  # model-a skipped while cooling down


async def test_all_models_limited(configured, monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(429, json={"error": {}}))
    with pytest.raises(llm.LLMUnavailable, match="llm_rate_limited"):
        await llm.chat([], [])


async def test_tool_use_failed_and_errors(configured, monkeypatch):
    _mock(monkeypatch, lambda r: httpx.Response(400, json={"error": {"code": "tool_use_failed"}}))
    with pytest.raises(llm.ToolUseFailed):
        await llm.chat([], [], "required")
    _mock(monkeypatch, lambda r: httpx.Response(500, text="boom"))
    with pytest.raises(llm.LLMUnavailable, match="llm_http_500"):
        await llm.chat([], [])
    _mock(monkeypatch, lambda r: httpx.Response(200, json={"nope": 1}))
    with pytest.raises(llm.LLMUnavailable, match="llm_bad_response"):
        await llm.chat([], [])


async def test_timeout(configured, monkeypatch):
    def handler(request):
        raise httpx.ReadTimeout("slow")

    _mock(monkeypatch, handler)
    with pytest.raises(llm.LLMUnavailable, match="llm_timeout"):
        await llm.chat([], [])
