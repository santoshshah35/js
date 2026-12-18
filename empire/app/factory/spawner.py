"""Agent factory: creates business agents (with their role agents) and decides
when a profitable business may fund a child.

Agents replicate *configuration* (instructions, workflows, playbooks, memory),
never the model. Every spawned agent gets its own id, objective, hard budget,
workspace, memory and permissions.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy.orm import Session

from app import config, memory, ops
from app.finance.ledger import allocation
from app.models import Agent, Business, CapitalGrant, Expense, Opportunity, utcnow
from app.policy import get_policy

ROLES = ("product", "growth", "sales", "manager")

DEFAULT_PERMISSIONS = {
    # what an agent may do without asking the owner
    "llm_calls": True, "web_research": True, "publish_owned_site": True,
    "publish_external_social": False,   # drafts only -> owner approval
    "create_payment_listing": False,    # owner-only (account ownership)
    "spend_outside_budget": False, "change_policy": False, "change_permissions": False,
    "register_domain": False, "paid_ads": False,
}

DEFAULT_WORKFLOW = {
    "lifecycle": ["researching", "building", "qa", "launch_prep", "awaiting_listing", "live"],
    "max_build_attempts": 3, "max_research_rounds": 3,
}


def get_master(db: Session) -> Agent:
    master = db.query(Agent).filter(Agent.role == "master").first()
    if not master:
        master = Agent(name="Master Agent", role="master", objective="Discover, launch and grow profitable "
                       "digital-product businesses within owner-set limits.", budget_limit_usd=0.0,
                       permissions={**DEFAULT_PERMISSIONS}, config={"workflow": DEFAULT_WORKFLOW})
        master.workspace_path = str(config.settings.workspace("master"))
        db.add(master)
        db.flush()
    return master


def business_agent_count(db: Session) -> int:
    return db.query(Agent).filter(Agent.role == "business", Agent.status != "terminated").count()


def spawn_business(db: Session, parent: Agent, *, budget_usd: float, funded_from: str,
                   from_business: Business | None = None, objective: str = "") -> tuple[Agent, Business]:
    policy = get_policy(db)
    if business_agent_count(db) >= policy["max_agents"]:
        raise PermissionError(f"agent limit reached ({policy['max_agents']})")
    generation = parent.generation + 1 if parent.role == "business" else 1
    if generation > policy["max_generation"]:
        raise PermissionError(f"generation limit reached ({policy['max_generation']})")
    if budget_usd > config.settings.hard_max_child_budget_usd * (2 if funded_from == "owner_seed" else 1):
        raise PermissionError("budget exceeds hard cap")

    agent = Agent(name=f"Business Agent G{generation}", role="business", parent_id=parent.id,
                  generation=generation, budget_limit_usd=budget_usd,
                  objective=objective or "Find an evidence-backed digital product niche, build it, sell it, grow it.",
                  permissions={**DEFAULT_PERMISSIONS}, config={**(parent.config or {}), "workflow": DEFAULT_WORKFLOW})
    db.add(agent)
    db.flush()
    agent.workspace_path = str(config.settings.workspace(agent.id))
    biz = Business(agent_id=agent.id, parent_business_id=from_business.id if from_business else None,
                   budget_limit_usd=budget_usd, funded_from=funded_from, stage="researching")
    db.add(biz)
    db.flush()
    agent.business_id = biz.id
    agent.name = f"Business Agent G{generation} ({biz.id[-6:]})"
    for role in ROLES:
        db.add(Agent(name=f"{role.title()} Agent ({biz.id[-6:]})", role=role, parent_id=agent.id, business_id=biz.id,
                     generation=generation, budget_limit_usd=0.0, objective=f"{role} for {biz.id}",
                     permissions={**DEFAULT_PERMISSIONS}, workspace_path=agent.workspace_path))
    if from_business is not None:
        db.add(CapitalGrant(from_business_id=from_business.id, to_agent_id=agent.id, amount_usd=budget_usd))
    inherited = memory.inherit(db, parent.id, agent.id) if parent.role == "business" else 0
    db.flush()
    ops.record(db, "factory.spawn", f"Spawned {agent.name} with ${budget_usd:.2f} ({funded_from}); "
               f"inherited {inherited} memories", agent_id=agent.id, business_id=biz.id, notify=True,
               data={"parent": parent.id, "generation": generation})
    return agent, biz


def expansion_check(db: Session, business: Business) -> tuple[bool, list[str], dict]:
    policy = get_policy(db)
    alloc = allocation(db, business.id, policy)
    agent = db.get(Agent, business.agent_id)
    reasons = []
    if policy["kill_switch"]:
        reasons.append("kill switch active")
    if not policy["autonomous_expansion"]:
        reasons.append("autonomous expansion disabled by owner")
    if business.stage != "live" or agent is None or agent.status != "active":
        reasons.append("business is not live/active")
    if alloc["sales_count"] < policy["min_real_sales_to_expand"]:
        reasons.append(f"needs {policy['min_real_sales_to_expand']} real sale(s), has {alloc['sales_count']}")
    if alloc["net_profit_usd"] < policy["min_net_profit_to_expand_usd"]:
        reasons.append(f"net profit ${alloc['net_profit_usd']:.2f} < ${policy['min_net_profit_to_expand_usd']:.2f}")
    budget = policy["child_budget_usd"]
    if alloc["reinvest_available_usd"] < budget:
        reasons.append(f"reinvestment pool ${alloc['reinvest_available_usd']:.2f} < child budget ${budget:.2f}")
    month_cost = sum(e.amount_usd for e in db.query(Expense).filter(
        Expense.business_id == business.id, Expense.created_at >= utcnow() - timedelta(days=30)).all())
    if alloc["reserve_usd"] < month_cost:
        reasons.append(f"operating reserve ${alloc['reserve_usd']:.2f} does not cover 30-day costs ${month_cost:.2f}")
    if business_agent_count(db) >= policy["max_agents"]:
        reasons.append("agent limit reached")
    if agent and agent.generation + 1 > policy["max_generation"]:
        reasons.append("generation limit reached")
    children = db.query(Business).filter(Business.parent_business_id == business.id).all()
    if any(c.stage not in ("live", "failed", "terminated", "paused") for c in children):
        reasons.append("a previous child is still pre-launch (one at a time)")
    if children:
        last = max(c.created_at for c in children)
        cooldown = timedelta(days=14 / (1 + max(0.0, alloc["net_profit_usd"]) / 100))  # more profit -> faster
        if utcnow() - last < cooldown:
            reasons.append(f"cooldown: next spawn after {(last + cooldown).isoformat(timespec='minutes')}")
    lead = viable_unclaimed_opportunity(db, policy)
    if lead is None:
        reasons.append("no viable unclaimed opportunity in research pool")
    return (not reasons), reasons, {"allocation": alloc, "lead": lead.id if lead else None, "budget": budget}


def viable_unclaimed_opportunity(db: Session, policy: dict) -> Opportunity | None:
    claimed = {b.opportunity_id for b in db.query(Business).filter(Business.opportunity_id.isnot(None)).all()}
    q = db.query(Opportunity).filter(Opportunity.status == "candidate",
                                     Opportunity.score >= policy["opportunity_min_score"]).order_by(Opportunity.score.desc())
    return next((o for o in q.all() if o.id not in claimed), None)


def maybe_expand(db: Session, business: Business) -> Agent | None:
    ok, reasons, info = expansion_check(db, business)
    if not ok:
        return None
    parent = db.get(Agent, business.agent_id)
    lead = db.get(Opportunity, info["lead"])
    child, _ = spawn_business(db, parent, budget_usd=info["budget"], funded_from="reinvestment",
                              from_business=business,
                              objective=f"Independently research and launch a new digital product. Starting lead "
                                        f"from parent research (verify, don't assume): {lead.title} -- {lead.problem}")
    memory.remember(db, parent.id, "playbook", "expansion",
                    f"Funded child {child.id} with ${info['budget']:.2f} after net profit "
                    f"${info['allocation']['net_profit_usd']:.2f}", outcome="worked", business_id=business.id)
    return child
