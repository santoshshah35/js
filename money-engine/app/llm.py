"""LLM provider abstraction with cost tracking and safety checks.

Every call: kill switch / budget / rate-limit check -> provider call -> usage row +
expense ledger entry for the real cost. Providers:
  * anthropic – official `anthropic` SDK, structured JSON output
  * openai    – Chat Completions over HTTPS with a JSON schema response format
  * mock      – development/testing only; refuses to run in production
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

import httpx

from app import config
from app.finance import record
from app.models import Agent, ApiUsage
from app.safety import authorize_spend, check_rate_limit, require_permission


class LLMError(Exception):
    pass


@dataclass
class LLMResult:
    data: dict
    input_tokens: int
    output_tokens: int
    model: str
    simulated: bool = False


MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "8000"))
GEMINI_MAX_TOKENS = int(os.getenv("GEMINI_MAX_TOKENS", "32000"))  # Gemini counts thinking tokens here too
# Models that accept the server-side refusal fallback parameter.
_FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-1", "claude-fable-5-2"}


class AnthropicProvider:
    name = "anthropic"

    def __init__(self):
        import anthropic

        if not config.settings.anthropic_api_key:
            raise LLMError("ANTHROPIC_API_KEY is not set")
        self.client = anthropic.Anthropic(api_key=config.settings.anthropic_api_key)

    def complete(self, system: str, prompt: str, schema: dict, purpose: str) -> LLMResult:
        st = config.settings
        kwargs = dict(
            model=st.llm_model,
            max_tokens=MAX_TOKENS,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": st.llm_effort, "format": {"type": "json_schema", "schema": schema}},
        )
        if st.llm_model in _FALLBACK_MODELS and os.getenv("LLM_FALLBACKS", "default") != "off":
            resp = self.client.beta.messages.create(
                betas=["server-side-fallback-2026-07-01"], fallbacks="default", **kwargs)
        else:
            resp = self.client.messages.create(**kwargs)
        if resp.stop_reason == "refusal":
            raise LLMError(f"model declined the request ({purpose})")
        if resp.stop_reason == "max_tokens":
            raise LLMError("response truncated at max_tokens")
        text = next((b.text for b in resp.content if b.type == "text"), None)
        if text is None:
            raise LLMError("no text in response")
        return LLMResult(json.loads(text), resp.usage.input_tokens, resp.usage.output_tokens, resp.model)


class OpenAIProvider:
    name = "openai"

    def complete(self, system: str, prompt: str, schema: dict, purpose: str) -> LLMResult:
        st = config.settings
        if not st.openai_api_key:
            raise LLMError("OPENAI_API_KEY is not set")
        r = httpx.post(
            os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1") + "/chat/completions",
            headers={"Authorization": f"Bearer {st.openai_api_key}"},
            json={
                "model": st.llm_model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                "response_format": {"type": "json_schema",
                                    "json_schema": {"name": purpose, "schema": schema, "strict": True}},
            },
            timeout=300,
        )
        r.raise_for_status()
        body = r.json()
        return LLMResult(json.loads(body["choices"][0]["message"]["content"]),
                         body["usage"]["prompt_tokens"], body["usage"]["completion_tokens"], st.llm_model)


class GeminiProvider:
    """Google Gemini (works with the free tier: aistudio.google.com -> Get API key).
    Uses the newest stable 'flash' model unless GEMINI_MODEL is set."""
    name = "gemini"
    API = "https://generativelanguage.googleapis.com/v1beta"
    _models_cache: list[str] | None = None
    SKIP = ("lite", "image", "tts", "live", "audio", "embedding", "exp", "thinking", "native", "computer")
    MAX_MODELS_TRIED = 3

    def __init__(self):
        if not config.settings.gemini_api_key:
            raise LLMError("GEMINI_API_KEY is not set")
        self.headers = {"x-goog-api-key": config.settings.gemini_api_key}

    @staticmethod
    def _rank(n: str):
        """Stable before preview, then newest version first."""
        ver = [int(x) for x in re.findall(r"\d+", n.split("flash")[0])] or [0]
        return ("preview" not in n, ver, "latest" not in n, -len(n))

    def models(self) -> list[str]:
        """Models to try, best first. GEMINI_MODEL pins the first choice."""
        if GeminiProvider._models_cache is None:
            r = httpx.get(f"{self.API}/models", headers=self.headers, params={"pageSize": 1000}, timeout=30)
            if r.status_code >= 400:
                raise LLMError(f"Gemini model list failed ({r.status_code}): {r.text[:300]}")
            names = [m["name"].removeprefix("models/") for m in r.json().get("models", [])
                     if "generateContent" in m.get("supportedGenerationMethods", [])]
            flash = sorted((n for n in names if "flash" in n and not any(k in n for k in self.SKIP)),
                           key=self._rank, reverse=True)
            if not flash and not config.settings.gemini_model:
                raise LLMError(f"no Gemini flash model available to this key (set GEMINI_MODEL); saw {names[:10]}")
            GeminiProvider._models_cache = flash
        pinned = (config.settings.gemini_model or "").removeprefix("models/")
        return ([pinned] if pinned else []) + [m for m in GeminiProvider._models_cache if m != pinned]

    def model(self) -> str:
        return self.models()[0]

    def _call(self, model: str, body: dict) -> httpx.Response:
        return httpx.post(f"{self.API}/models/{model}:generateContent", headers=self.headers, json=body, timeout=300)

    def _request(self, model: str, base: dict, schema: dict) -> httpx.Response:
        gen = {"maxOutputTokens": GEMINI_MAX_TOKENS}
        r = self._call(model, base | {"generationConfig": gen | {
            "responseFormat": {"text": {"mimeType": "APPLICATION_JSON", "schema": schema}}}})
        if r.status_code == 400:
            # models that don't know responseFormat yet: the previous structured-output fields
            first = r.text[:300]
            r = self._call(model, base | {"generationConfig": gen | {
                "responseMimeType": "application/json", "responseJsonSchema": schema}})
            if r.status_code == 400:
                raise LLMError(f"Gemini rejected the request: {first} | {r.text[:300]}")
        return r

    def complete(self, system: str, prompt: str, schema: dict, purpose: str) -> LLMResult:
        from app.safety import LimitExceeded

        base = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        busy, limited = [], []
        for model in self.models()[:self.MAX_MODELS_TRIED]:
            r = self._request(model, base, schema)
            if r.status_code == 404:
                GeminiProvider._models_cache = None  # model retired: list models again next time
                continue
            if r.status_code == 429:      # this model's free quota is used up: another model has its own
                limited.append(model)
                continue
            if r.status_code in (500, 502, 503, 504):  # Google overloaded: try another model
                busy.append(model)
                continue
            if r.status_code >= 400:
                raise LLMError(f"Gemini request failed ({r.status_code}): {r.text[:400]}")
            return self._parse(r.json(), model, purpose)
        if busy:
            raise LimitExceeded(f"Google's AI is busy right now (high demand on {', '.join(busy)}); will retry later")
        if limited:
            raise LimitExceeded("Gemini free-tier rate limit reached; will retry later")
        raise LLMError("no Gemini model accepted the request")

    def _parse(self, body: dict, model: str, purpose: str) -> LLMResult:
        if (body.get("promptFeedback") or {}).get("blockReason"):
            raise LLMError(f"Gemini blocked the request ({purpose}): {body['promptFeedback']['blockReason']}")
        cand = (body.get("candidates") or [{}])[0]
        reason = cand.get("finishReason")
        if reason == "MAX_TOKENS":
            raise LLMError("response truncated at max tokens")
        if reason not in (None, "STOP"):
            raise LLMError(f"Gemini stopped ({reason}) for {purpose}")
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []) if not p.get("thought"))
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise LLMError(f"Gemini returned invalid JSON for {purpose}: {e}") from e
        u = body.get("usageMetadata") or {}
        out = (u.get("candidatesTokenCount") or 0) + (u.get("thoughtsTokenCount") or 0)
        return LLMResult(data, u.get("promptTokenCount") or 0, out, body.get("modelVersion") or model)


class MockProvider:
    """Deterministic canned output. DEVELOPMENT / TEST ONLY."""
    name = "mock"

    def complete(self, system: str, prompt: str, schema: dict, purpose: str) -> LLMResult:
        if config.settings.is_production:
            raise LLMError("mock LLM provider is disabled in production mode")
        from app import mock_data

        return LLMResult(mock_data.respond(purpose, prompt), 0, 0, "mock", simulated=True)


def get_provider():
    p = config.settings.llm_provider
    if p == "anthropic":
        return AnthropicProvider()
    if p == "openai":
        return OpenAIProvider()
    if p == "gemini":
        return GeminiProvider()
    if p == "mock":
        return MockProvider()
    raise LLMError(f"unknown LLM_PROVIDER '{p}'")


def estimate_cost(prompt: str, system: str) -> float:
    st = config.settings
    if st.llm_provider == "mock":
        return 0.0
    in_tok = (len(prompt) + len(system)) / 3.5
    return (in_tok * st.llm_input_price + MAX_TOKENS * st.llm_output_price) / 1_000_000


def complete_json(s, agent: Agent, role: str, purpose: str, system: str, prompt: str, schema: dict,
                  provider=None) -> dict:
    require_permission(s, role, "llm", agent.id)
    check_rate_limit(s, agent)
    authorize_spend(s, agent, estimate_cost(prompt, system), "llm_api", actor=role)
    provider = provider or get_provider()
    res = provider.complete(system, prompt, schema, purpose)
    st = config.settings
    cost = (res.input_tokens * st.llm_input_price + res.output_tokens * st.llm_output_price) / 1_000_000
    s.add(ApiUsage(agent_id=agent.id, provider=provider.name, model=res.model, input_tokens=res.input_tokens,
                   output_tokens=res.output_tokens, cost=cost, simulated=res.simulated))
    if cost > 0:
        record(s, agent_id=agent.id, kind="expense", category="llm_api", amount=cost, source="llm",
               description=f"{role}:{purpose} {res.input_tokens}in/{res.output_tokens}out")
    s.flush()
    return res.data
