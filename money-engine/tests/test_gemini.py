"""Gemini provider (free tier) with the HTTP layer stubbed."""
import json
from types import SimpleNamespace

import pytest

from app import config, llm
from app.agents import factory
from app.db import session_scope
from app.finance import agent_pnl
from app.safety import LimitExceeded


def resp(status, body):
    return SimpleNamespace(status_code=status, text=json.dumps(body), json=lambda: body)


MODELS = {"models": [
    {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-3-flash-preview", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-3-flash-lite", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-3-flash-image", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-3-pro", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/text-embedding-9", "supportedGenerationMethods": ["embedContent"]},
]}
OK = {"candidates": [{"finishReason": "STOP", "content": {"parts": [
    {"text": "thinking...", "thought": True}, {"text": '{"ok": true}'}]}}],
      "usageMetadata": {"promptTokenCount": 100, "candidatesTokenCount": 50, "thoughtsTokenCount": 30},
      "modelVersion": "gemini-3-flash-preview"}


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", "g-test")
    monkeypatch.delenv("LLM_INPUT_PRICE_PER_MTOK", raising=False)
    monkeypatch.delenv("LLM_OUTPUT_PRICE_PER_MTOK", raising=False)
    config.reload_settings()
    llm.GeminiProvider._models_cache = None
    calls = []
    monkeypatch.setattr(llm.httpx, "get", lambda url, headers, params, timeout: (
        calls.append(("GET", url, None)), resp(200, MODELS))[1])
    return calls


def test_picks_newest_flash_and_parses_json(gemini, monkeypatch):
    def post(url, headers, json, timeout):
        gemini.append(("POST", url, json))
        assert headers == {"x-goog-api-key": "g-test"}
        return resp(200, OK)
    monkeypatch.setattr(llm.httpx, "post", post)
    res = llm.get_provider().complete("sys", "hi", {"type": "object"}, "x")
    assert res.data == {"ok": True} and (res.input_tokens, res.output_tokens) == (100, 80)
    url, body = gemini[-1][1], gemini[-1][2]
    assert url.endswith("/models/gemini-2.5-flash:generateContent")
    assert body["generationConfig"]["responseFormat"]["text"] == {"mimeType": "APPLICATION_JSON",
                                                                  "schema": {"type": "object"}}
    assert body["systemInstruction"]["parts"][0]["text"] == "sys"


def test_falls_back_to_legacy_schema_fields(gemini, monkeypatch):
    bodies = []

    def post(url, headers, json, timeout):
        bodies.append(json)
        return resp(400, {"error": "Unknown name responseFormat"}) if len(bodies) == 1 else resp(200, OK)
    monkeypatch.setattr(llm.httpx, "post", post)
    assert llm.get_provider().complete("s", "p", {"type": "object"}, "x").data == {"ok": True}
    assert bodies[1]["generationConfig"]["responseJsonSchema"] == {"type": "object"}
    assert bodies[1]["generationConfig"]["responseMimeType"] == "application/json"


def test_rate_limit_defers_instead_of_failing(gemini, monkeypatch):
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: resp(429, {"error": "quota"}))
    with pytest.raises(LimitExceeded):
        llm.get_provider().complete("s", "p", {}, "x")


def test_safety_block_and_truncation(gemini, monkeypatch):
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: resp(200, {"promptFeedback": {"blockReason": "SAFETY"}}))
    with pytest.raises(llm.LLMError):
        llm.get_provider().complete("s", "p", {}, "x")
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: resp(200, {"candidates": [{"finishReason": "MAX_TOKENS"}]}))
    with pytest.raises(llm.LLMError):
        llm.get_provider().complete("s", "p", {}, "x")


def test_free_tier_costs_nothing_and_counts_as_ready(gemini, monkeypatch):
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: resp(200, OK))
    assert config.settings.llm_ready()
    with session_scope() as s:
        a = factory.create_agent(s, name="r", budget=1)
        assert llm.complete_json(s, a, "research", "x", "s", "p", {"type": "object"}) == {"ok": True}
        assert agent_pnl(s, a.id)["expenses"] == 0


def test_explicit_model_setting(gemini, monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "models/gemini-2.5-flash")
    config.reload_settings()
    assert llm.GeminiProvider().model() == "gemini-2.5-flash"


def test_busy_model_falls_back_to_another(gemini, monkeypatch):
    tried = []

    def post(url, headers, json, timeout):
        tried.append(url.split("/models/")[1].split(":")[0])
        return resp(503, {"error": "high demand"}) if len(tried) == 1 else resp(200, OK)
    monkeypatch.setattr(llm.httpx, "post", post)
    assert llm.get_provider().complete("s", "p", {}, "x").data == {"ok": True}
    assert tried == ["gemini-2.5-flash", "gemini-3-flash-preview"]


def test_all_busy_defers_without_failing(gemini, monkeypatch):
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: resp(503, {"error": "high demand"}))
    with pytest.raises(LimitExceeded, match="busy right now"):
        llm.get_provider().complete("s", "p", {}, "x")


def test_busy_task_is_deferred_not_failed(gemini, monkeypatch):
    from sqlalchemy import select

    from app import worker
    from app.models import Agent, Task
    monkeypatch.setattr(llm.httpx, "post", lambda *a, **k: resp(503, {"error": "high demand"}))
    with session_scope() as s:
        factory.create_agent(s, name="r", budget=5)
    worker.tick()
    with session_scope() as s:
        t = s.scalars(select(Task).where(Task.kind == "find_opportunities")).one()
        a = s.scalars(select(Agent)).one()
        assert t.status == "pending" and t.attempts == 0 and a.consecutive_failures == 0
        from app.live import live
        assert "busy right now" in live(s)[0]["now"]["text"]
