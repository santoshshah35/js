"""Master CEO Agent: schedules work for every agent, evaluates performance,
pauses losers, records lessons and asks the factory to expand when rules allow."""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select

from app.agents import factory
from app.agents.common import remember
from app.core import activity, audit, get_policy, notify
from app.finance import agent_pnl
from app.models import Agent, Business, Inquiry, Task, now
from app.safety import ApprovalRequired, agent_remaining_budget

STAGE_TASK = {"research": ("research", "find_opportunities"), "building": ("builder", "launch_business")}
OPERATING = [("finance", "sync_finance"), ("support", "answer_inquiries"),
             ("marketing", "create_content"), ("sales", "run_pipeline")]
EVALUATE_EVERY = timedelta(hours=1)


def enqueue(s, agent_id: int | None, role: str, kind: str, payload: dict | None = None) -> Task:
    t = Task(agent_id=agent_id, role=role, kind=kind, payload=payload or {})
    s.add(t)
    s.flush()
    return t


def _last_task(s, agent_id: int | None, kind: str) -> Task | None:
    return s.scalar(select(Task).where(Task.agent_id == agent_id, Task.kind == kind)
                    .order_by(Task.id.desc()).limit(1))


def _open_tasks(s, agent_id: int | None) -> int:
    return s.scalar(select(func.count(Task.id)).where(Task.agent_id == agent_id,
                                                      Task.status.in_(["pending", "running"])))


def schedule(s) -> list[Task]:
    """Called every worker tick. Enqueues at most one task per idle agent."""
    created = []
    for agent in s.scalars(select(Agent).where(Agent.status == "active")).all():
        if _open_tasks(s, agent.id):
            continue
        if agent.stage in STAGE_TASK:
            created.append(enqueue(s, agent.id, *STAGE_TASK[agent.stage]))
            continue
        cadence = agent.config.get("cadence_minutes", {})
        for role, kind in OPERATING:
            if role == "support" and not s.scalar(
                    select(func.count(Inquiry.id)).join(Business).where(Business.agent_id == agent.id,
                                                                        Inquiry.status == "open")):
                continue
            last = _last_task(s, agent.id, kind)
            if last is None or last.updated_at < now() - timedelta(minutes=cadence.get(role, 60)):
                created.append(enqueue(s, agent.id, role, kind))
                break
    last_eval = _last_task(s, None, "evaluate_network")
    if not _open_tasks(s, None) and (last_eval is None or last_eval.updated_at < now() - EVALUATE_EVERY):
        created.append(enqueue(s, None, "ceo", "evaluate_network"))
    return created


def evaluate(s, _agent, task) -> dict:
    pol = get_policy(s)
    paused, spawned, lessons = [], [], 0
    for agent in s.scalars(select(Agent).where(Agent.status == "active")).all():
        pnl = agent_pnl(s, agent.id)
        age_days = (now() - agent.created_at).total_seconds() / 86400
        reason = None
        if agent.consecutive_failures >= pol.max_consecutive_failures:
            agent.status, reason = "failed", f"{agent.consecutive_failures} consecutive task failures"
        elif age_days > pol.loss_grace_days and pnl["operating_profit"] < -pol.max_loss_per_agent:
            agent.status, reason = "paused", f"loss ${-pnl['operating_profit']:.2f} after {age_days:.0f} days"
        elif agent_remaining_budget(s, agent) <= 0.01:
            agent.status, reason = "paused", "budget exhausted"
        if reason:
            agent.status_reason = reason
            paused.append(agent.uid)
            audit(s, "ceo", "pause_agent", agent_id=agent.id, reason=reason)
            notify(s, f"Agent {agent.uid} -> {agent.status}: {reason}", "warn")
            activity(s, agent.id, "alert", f"Stopped ({agent.status}): {reason}")
            continue
        for b in s.scalars(select(Business).where(Business.agent_id == agent.id)).all():
            conv = (b.checkout_clicks / b.page_views) if b.page_views else None
            remember(s, agent, "lesson", {"business": b.name, "niche": b.niche, "price": b.price_usd,
                                          "views": b.page_views, "checkout_clicks": b.checkout_clicks,
                                          "click_rate": conv, "operating_profit": pnl["operating_profit"]})
            lessons += 1
        if agent.stage == "operating":
            try:
                child = factory.spawn(s, agent, actor="ceo")
            except ApprovalRequired:
                child = None
            if child:
                spawned.append(child.uid)
    return {"paused": paused, "spawned": spawned, "lessons": lessons}
