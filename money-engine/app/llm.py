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
