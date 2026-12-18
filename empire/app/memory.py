"""Persistent per-agent memory: lessons, failures, experiments, playbooks.

Child agents inherit their parent's playbooks and lessons (copied, tagged
``inherited_from``) so successful workflows are reused while each agent keeps
its own independent history.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app.models import Memory


def remember(db: Session, agent_id: str, kind: str, topic: str, content: str, *,
             outcome: str | None = None, business_id: str | None = None, weight: float = 1.0) -> Memory:
    m = Memory(agent_id=agent_id, kind=kind, topic=topic[:200], content=content,
               outcome=outcome, business_id=business_id, weight=weight)
    db.add(m)
    db.flush()
    return m


def recall(db: Session, agent_id: str, kinds: tuple[str, ...] | None = None, limit: int = 30) -> list[Memory]:
    q = db.query(Memory).filter(Memory.agent_id == agent_id)
    if kinds:
        q = q.filter(Memory.kind.in_(kinds))
    return q.order_by(Memory.weight.desc(), Memory.created_at.desc()).limit(limit).all()


def recall_text(db: Session, agent_id: str, kinds: tuple[str, ...] | None = None, limit: int = 20) -> str:
    items = recall(db, agent_id, kinds, limit)
    if not items:
        return "(no prior memory)"
    return "\n".join(f"- [{m.kind}/{m.outcome or 'n/a'}] {m.topic}: {m.content}" for m in items)


def inherit(db: Session, parent_id: str, child_id: str) -> int:
    n = 0
    for m in recall(db, parent_id, ("playbook", "lesson", "failure"), limit=50):
        db.add(Memory(agent_id=child_id, kind=m.kind, topic=m.topic, content=m.content,
                      outcome=m.outcome, weight=m.weight * 0.8, inherited_from=parent_id))
        n += 1
    db.flush()
    return n
