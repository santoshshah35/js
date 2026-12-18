from __future__ import annotations

import difflib
import os

from sqlalchemy import select

from app import config
from app.models import Agent, AgentMemory, Business, Opportunity


def workspace(agent: Agent) -> str:
    """Per-agent isolated working directory (products, exports, logs)."""
    d = agent.workspace or os.path.join(config.settings.workspaces_dir, agent.uid)
    os.makedirs(os.path.join(d, "products"), exist_ok=True)
    agent.workspace = d
    return d


def remember(s, agent: Agent, key: str, value: dict) -> None:
    s.add(AgentMemory(agent_id=agent.id, key=key, value=value))
    s.flush()


def recall(s, agent: Agent, key: str | None = None, limit: int = 20) -> list[dict]:
    q = select(AgentMemory).where(AgentMemory.agent_id == agent.id)
    if key:
        q = q.where(AgentMemory.key == key)
    return [m.value | {"key": m.key} for m in s.scalars(q.order_by(AgentMemory.id.desc()).limit(limit))]


def _norm(t: str) -> str:
    return " ".join(t.lower().split())


def is_duplicate(s, niche: str, title: str, *, exclude_opportunity: int | None = None) -> str | None:
    """Duplicate business detection across the WHOLE network (not just one agent)."""
    n, t = _norm(niche), _norm(title)
    for b in s.scalars(select(Business)).all():
        if difflib.SequenceMatcher(None, n, _norm(b.niche)).ratio() >= 0.8 or \
                difflib.SequenceMatcher(None, t, _norm(b.name)).ratio() >= 0.85:
            return f"similar to business #{b.id} '{b.name}'"
    for o in s.scalars(select(Opportunity).where(Opportunity.status == "selected")).all():
        if o.id == exclude_opportunity:
            continue
        if difflib.SequenceMatcher(None, n, _norm(o.niche)).ratio() >= 0.8:
            return f"similar to selected opportunity #{o.id} '{o.title}'"
    return None


def strict_schema(props: dict) -> dict:
    """JSON schema object with every property required and no extras (structured-output friendly)."""
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


STR = {"type": "string"}
NUM = {"type": "number"}
INT = {"type": "integer"}
BOOL = {"type": "boolean"}


def arr(item: dict) -> dict:
    return {"type": "array", "items": item}


def mock_mode() -> bool:
    """True when content is produced by the dev-only mock LLM (records get simulated=True)."""
    return config.settings.llm_provider == "mock"
