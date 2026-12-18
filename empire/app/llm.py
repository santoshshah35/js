"""Claude API wrapper with hard budget enforcement and metered cost recording.

Every call:
  1. estimates the worst-case cost and refuses if the agent's budget, the
     business budget, or the daily API cap would be exceeded;
  2. calls the model;
  3. records the *actual* cost (from returned token usage) as an Expense row
     attributed to the agent and business.

If no API key is configured, ``LLMUnavailable`` is raised -- the system never
substitutes invented output for a missing model.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import config
from app.models import Agent, Business, Expense, utcnow

# USD per 1M tokens (input, output). Source: Anthropic pricing table, Nov 2026.
PRICING = {
    "claude-opus-5-5": (4.00, 20.00),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-fable-5-2": (8.00, 40.00),
}
WEB_SEARCH_USD_PER_USE = 0.01


class LLMUnavailable(RuntimeError):
    pass


class BudgetExceeded(RuntimeError):
    pass


class LLMBackend(Protocol):
    def call(self, *, system: str, prompt: str, max_tokens: int, schema: dict | None,
             web_search: bool) -> dict: ...


def _price(model: str) -> tuple[float, float]:
    return PRICING.get(model, PRICING["claude-opus-5-5"])


def spent_by_agent(db: Session, agent_id: str) -> float:
    return float(db.query(func.coalesce(func.sum(Expense.amount_usd), 0.0))
                 .filter(Expense.agent_id == agent_id).scalar())


def spent_by_business(db: Session, business_id: str) -> float:
    return float(db.query(func.coalesce(func.sum(Expense.amount_usd), 0.0))
                 .filter(Expense.business_id == business_id).scalar())


def api_spend_since(db: Session, since: datetime) -> float:
    return float(db.query(func.coalesce(func.sum(Expense.amount_usd), 0.0))
                 .filter(Expense.category == "api", Expense.created_at >= since).scalar())


def check_budget(db: Session, agent: Agent, business: Business | None, estimate_usd: float) -> None:
    from app.policy import get_policy

    policy = get_policy(db)
    day_spend = api_spend_since(db, utcnow() - timedelta(days=1))
    if day_spend + estimate_usd > policy["daily_api_cap_usd"]:
        raise BudgetExceeded(f"daily API cap ${policy['daily_api_cap_usd']:.2f} reached (spent ${day_spend:.2f} in 24h)")
    # Role agents draw on their business agent's budget.
    budget_agent = agent
    if agent.role in ("product", "growth", "sales", "manager") and agent.parent_id:
        budget_agent = db.get(Agent, agent.parent_id) or agent
    if business is not None:
        spent = spent_by_business(db, business.id)
        if spent + estimate_usd > business.budget_limit_usd:
            raise BudgetExceeded(f"business {business.id} budget ${business.budget_limit_usd:.2f} reached (spent ${spent:.2f})")
    elif budget_agent.budget_limit_usd > 0:
        spent = spent_by_agent(db, budget_agent.id)
        if spent + estimate_usd > budget_agent.budget_limit_usd:
            raise BudgetExceeded(f"agent {budget_agent.id} budget reached")


class AnthropicBackend:
    def __init__(self, api_key: str, model: str, effort: str):
        import anthropic

        self.client = anthropic.Anthropic(api_key=api_key, max_retries=3)
        self.model = model
        self.effort = effort

    def call(self, *, system: str, prompt: str, max_tokens: int, schema: dict | None,
             web_search: bool) -> dict:
        output_config: dict[str, Any] = {"effort": self.effort}
        if schema is not None and not web_search:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        tools = [{"type": "web_search_20260318", "name": "web_search", "max_uses": 5}] if web_search else []
        kwargs: dict[str, Any] = dict(
            model=self.model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_config=output_config,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if tools:
            kwargs["tools"] = tools
        if max_tokens > 16000:
            with self.client.beta.messages.stream(**kwargs) as stream:
                resp = stream.get_final_message()
        else:
            resp = self.client.beta.messages.create(**kwargs)
        if resp.stop_reason == "refusal":
            raise RuntimeError("model declined the request")
        text_parts, sources = [], []
        for block in resp.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "web_search_tool_result" and isinstance(block.content, list):
                for r in block.content:
                    if getattr(r, "type", "") == "web_search_result":
                        sources.append({"url": r.url, "title": r.title})
        usage = resp.usage
        searches = 0
        stu = getattr(usage, "server_tool_use", None)
        if stu is not None:
            searches = getattr(stu, "web_search_requests", 0) or 0
        return {
            "text": "".join(text_parts),
            "input_tokens": usage.input_tokens + (getattr(usage, "cache_read_input_tokens", 0) or 0)
            + (getattr(usage, "cache_creation_input_tokens", 0) or 0),
            "output_tokens": usage.output_tokens,
            "web_searches": searches,
            "sources": sources,
            "stop_reason": resp.stop_reason,
            "model": self.model,
        }


_backend_override: LLMBackend | None = None


def set_backend(backend: LLMBackend | None) -> None:
    """Used by the test-suite to inject a deterministic backend."""
    global _backend_override
    _backend_override = backend


def backend() -> LLMBackend:
    if _backend_override is not None:
        return _backend_override
    s = config.settings
    if not s.anthropic_api_key:
        raise LLMUnavailable("ANTHROPIC_API_KEY is not configured")
    return AnthropicBackend(s.anthropic_api_key, s.llm_model, s.llm_effort)


def available() -> bool:
    return _backend_override is not None or bool(config.settings.anthropic_api_key)


def _extract_json(text: str) -> Any:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
        if m:
            return json.loads(m.group(1))
        start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
        if start >= 0:
            return json.loads(text[start:text.rstrip().rfind("}" if text[start] == "{" else "]") + 1])
        raise


def call(db: Session, agent: Agent, *, purpose: str, system: str, prompt: str,
         business: Business | None = None, schema: dict | None = None, max_tokens: int = 8000,
         web_search: bool = False) -> dict:
    """Run one metered model call. Returns {'text','data'(if schema),'sources',...}."""
    model = config.settings.llm_model
    pin, pout = _price(model)
    est_in = (len(system) + len(prompt)) / 3.5
    estimate = est_in * pin / 1e6 + max_tokens * pout / 1e6 + (5 * WEB_SEARCH_USD_PER_USE if web_search else 0)
    check_budget(db, agent, business, estimate)

    result = backend().call(system=system, prompt=prompt, max_tokens=max_tokens, schema=schema,
                            web_search=web_search)
    cost = (result["input_tokens"] * pin + result["output_tokens"] * pout) / 1e6 \
        + result.get("web_searches", 0) * WEB_SEARCH_USD_PER_USE
    db.add(Expense(business_id=business.id if business else None, agent_id=agent.id, category="api",
                   amount_usd=round(cost, 6), description=f"LLM: {purpose}", source="metered",
                   meta={"model": result.get("model", model), "in": result["input_tokens"],
                         "out": result["output_tokens"], "web_searches": result.get("web_searches", 0)}))
    db.flush()
    result["cost_usd"] = cost
    if schema is not None or web_search:
        try:
            result["data"] = _extract_json(result["text"])
        except Exception as exc:
            raise RuntimeError(f"model returned non-JSON output for {purpose}: {exc}") from exc
    return result
