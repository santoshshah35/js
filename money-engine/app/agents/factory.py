"""Agent Factory: creates agents from the template, enforces expansion rules.

Agents replicate *configuration, workflows and capabilities* — never the model itself.
"""
from __future__ import annotations

import copy
import secrets
from datetime import timedelta

from sqlalchemy import func, select

from app.agents.common import is_duplicate, workspace
from app.core import activity, audit, get_policy, get_state, notify
from app.finance import agent_pnl, real_revenue, treasury
from app.models import Agent, Opportunity, now
from app.safety import ApprovalRequired, check_kill_switch, request_approval, require_permission

AGENT_TEMPLATE = {
    "roles": ["research", "builder", "marketing", "sales", "support", "finance"],
    "cadence_minutes": {"finance": 15, "support": 10, "marketing": 1440, "sales": 360},
    "max_articles": 20,
    "daily_spend_limit": 2.0,
}


def create_agent(s, *, name: str, budget: float, parent: Agent | None = None, niche_hint: str | None = None,
                 objective: str | None = None, overrides: dict | None = None) -> Agent:
    cfg = copy.deepcopy(AGENT_TEMPLATE)
    cfg.update(overrides or {})
    a = Agent(uid=f"agt_{secrets.token_hex(5)}", name=name, parent_id=parent.id if parent else None,
              depth=(parent.depth + 1) if parent else 0, budget=budget, niche_hint=niche_hint,
              daily_spend_limit=cfg["daily_spend_limit"], config=cfg)
    if objective:
        a.objective = objective
    s.add(a)
    s.flush()
    workspace(a)
    audit(s, "factory", "create_agent", agent_id=a.id, parent=a.parent_id, budget=budget, niche=niche_hint)
    return a


def spawn_eligibility(s, parent: Agent) -> tuple[bool, list[str]]:
    """Every rule must pass. Returns (ok, reasons_it_failed)."""
    pol, st, tr = get_policy(s), get_state(s), treasury(s)
    reasons = []
    if st.kill_switch:
        reasons.append("kill switch active")
    if not pol.autonomous_spawning:
        reasons.append("autonomous spawning disabled")
    if parent.status != "active":
        reasons.append("parent not active")
    active = s.scalar(select(func.count(Agent.id)).where(Agent.status.in_(["active", "paused"])))
    if active >= pol.max_agents:
        reasons.append(f"max agents ({pol.max_agents}) reached")
    if parent.depth + 1 > pol.max_depth:
        reasons.append(f"max depth ({pol.max_depth}) reached")
    children = s.scalar(select(func.count(Agent.id)).where(Agent.parent_id == parent.id))
    if children >= pol.max_children_per_agent:
        reasons.append("parent has max children")
    if st.last_spawn_at and now() - st.last_spawn_at < timedelta(hours=pol.spawn_cooldown_hours):
        reasons.append("spawn cooldown")
    if tr["available_reinvestment"] < pol.new_agent_budget:
        reasons.append(f"reinvestment capital ${tr['available_reinvestment']:.2f} < ${pol.new_agent_budget:.2f}")
    if not tr["operating_expenses_covered"]:
        reasons.append("operating expenses not covered by operating reserve")
    pnl = agent_pnl(s, parent.id)
    if pnl["operating_profit"] < pol.min_agent_profit_to_spawn:
        reasons.append(f"parent profit ${pnl['operating_profit']:.2f} < ${pol.min_agent_profit_to_spawn:.2f}")
    if pol.require_real_revenue_before_spawn and real_revenue(s) <= 0 and _production():
        reasons.append("no real revenue yet in the network")
    return (not reasons), reasons


def _production() -> bool:
    from app import config

    return config.settings.is_production


def _pick_niche(s, parent: Agent) -> Opportunity | None:
    pol = get_policy(s)
    cands = s.scalars(select(Opportunity).where(Opportunity.agent_id == parent.id,
                                                Opportunity.status == "candidate")
                      .order_by(Opportunity.total_score.desc())).all()
    for o in cands:
        if o.scores.get("risk", 10) <= pol.max_risk_score and o.scores.get("fully_automatable") \
                and not is_duplicate(s, o.niche, o.title):
            return o
    return None


def spawn(s, parent: Agent, *, actor: str = "factory") -> Agent | None:
    require_permission(s, "factory", "spawn_agent", parent.id)
    check_kill_switch(s)
    ok, reasons = spawn_eligibility(s, parent)
    if not ok:
        audit(s, actor, "spawn_agent", agent_id=parent.id, allowed=False, reasons=reasons)
        return None
    pol = get_policy(s)
    if pol.new_agent_budget >= pol.approval_threshold and not pol.full_autonomy:
        appr = request_approval(s, parent.id, "spawn_agent_over_threshold", amount=pol.new_agent_budget)
        raise ApprovalRequired(appr.id, "new agent budget over approval threshold")
    opp = _pick_niche(s, parent)
    child = create_agent(
        s, name=f"{parent.name}/child-{secrets.token_hex(2)}", budget=pol.new_agent_budget, parent=parent,
        niche_hint=opp.niche if opp else None,
        objective=(f"Launch '{opp.title}': {opp.offer}" if opp else
                   f"Find an opportunity in a different niche from parent's ({parent.niche_hint or 'n/a'})."))
    if opp:  # hand the opportunity over; child goes straight to building
        opp.agent_id, opp.status = child.id, "selected"
        child.stage = "building"
    get_state(s).last_spawn_at = now()
    notify(s, f"Spawned agent {child.uid} from {parent.uid} with budget ${child.budget:.2f}")
    activity(s, parent.id, "network", f"Paid for a new agent '{child.name}' with ${child.budget:.2f} of profit")
    activity(s, child.id, "network", f"Created by '{parent.name}' with a ${child.budget:.2f} budget"
             + (f" to launch '{opp.title}'" if opp else ""))
    return child
