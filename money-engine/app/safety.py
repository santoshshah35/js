"""Security & financial controls. Every agent action that costs money or touches
the outside world goes through here; agents have no other path to spend.

* kill switch           – blocks everything
* per-agent limits      – daily spend limit + remaining budget
* global daily limit
* rate limit            – LLM calls per agent per hour
* approvals             – high-risk actions and spends above the threshold need an owner decision
* tool permissions      – each role may only use its allowed tools
* audit log             – every decision (allowed or denied) is recorded
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.db import durable_add
from app.core import audit, get_policy, get_state, notify
from app.models import Agent, ApiUsage, ApprovalRequest, Transaction, now


class SafetyError(Exception):
    pass


class KillSwitchActive(SafetyError):
    pass


class LimitExceeded(SafetyError):
    pass


class PermissionDenied(SafetyError):
    pass


class ApprovalRequired(SafetyError):
    def __init__(self, approval_id: int, msg: str):
        super().__init__(msg)
        self.approval_id = approval_id


# Tools each role may call. The factory is the only one allowed to spawn agents,
# only the builder can create payment links, etc.
ROLE_PERMISSIONS: dict[str, set[str]] = {
    "ceo": {"llm", "evaluate_agents", "enqueue_tasks", "pause_agent"},
    "research": {"llm", "save_opportunities"},
    "builder": {"llm", "publish_site", "stripe_create_payment_link", "generate_product"},
    "marketing": {"llm", "publish_site", "publish_content"},
    "sales": {"llm", "send_email_optin", "send_email_cold"},
    "support": {"llm", "send_email_reply"},
    "finance": {"stripe_read", "record_transaction", "profit_share", "send_email_delivery"},
    "factory": {"spawn_agent"},
}

# Actions that always require an approved ApprovalRequest from the owner.
HIGH_RISK_ACTIONS = {
    "send_email_cold",          # unsolicited outreach (anti-spam law exposure)
    "legal_commitment",
    "account_ownership_change",
    "refund",
    "large_payment",
    "human_fulfilled_service",  # selling a service someone must deliver
    "spawn_agent_over_threshold",
}

LLM_CALLS_PER_HOUR = int(os.getenv("LLM_CALLS_PER_HOUR", "30"))


def require_permission(s, role: str, tool: str, agent_id: int | None = None) -> None:
    if tool not in ROLE_PERMISSIONS.get(role, set()):
        audit(s, role, f"tool:{tool}", agent_id=agent_id, allowed=False, reason="permission denied")
        raise PermissionDenied(f"role '{role}' may not use tool '{tool}'")


def check_kill_switch(s) -> None:
    st = get_state(s)
    if st.kill_switch:
        raise KillSwitchActive(st.kill_reason or "emergency stop is active")


def _day_start() -> datetime:
    n = now()
    return n.replace(hour=0, minute=0, second=0, microsecond=0)


def spent_today(s, agent_id: int | None = None) -> float:
    q = select(func.coalesce(func.sum(Transaction.amount), 0.0)).where(
        Transaction.kind == "expense", Transaction.created_at >= _day_start()
    )
    if agent_id is not None:
        q = q.where(Transaction.agent_id == agent_id)
    return float(s.scalar(q))


def agent_remaining_budget(s, agent: Agent) -> float:
    from app.finance import agent_pnl

    return agent.budget + agent_pnl(s, agent.id)["net"]


def authorize_spend(s, agent: Agent, amount: float, category: str, *, actor: str = "system") -> None:
    """Raise unless `agent` may spend `amount` now. Records the decision."""
    check_kill_switch(s)
    pol = get_policy(s)

    def deny(reason: str, exc=LimitExceeded):
        audit(s, actor, f"spend:{category}", agent_id=agent.id, allowed=False, amount=amount, reason=reason)
        raise exc(reason)

    if agent.status != "active":
        deny(f"agent {agent.uid} is {agent.status}")
    if amount < 0:
        deny("negative spend")
    if spent_today(s, agent.id) + amount > agent.daily_spend_limit:
        deny(f"agent daily spend limit ${agent.daily_spend_limit:.2f} reached")
    if agent_remaining_budget(s, agent) - amount < 0:
        deny("agent budget exhausted")
    if spent_today(s) + amount > pol.global_daily_spend_limit:
        deny(f"global daily spend limit ${pol.global_daily_spend_limit:.2f} reached")
    if amount >= pol.approval_threshold and not pol.full_autonomy:
        approved = s.scalars(select(ApprovalRequest).where(
            ApprovalRequest.agent_id == agent.id, ApprovalRequest.action == "large_payment",
            ApprovalRequest.status == "approved", ApprovalRequest.amount >= amount)).first()
        if approved and approved.details.get("category") == category:
            mark_executed(s, approved)
            audit(s, actor, f"spend:{category}", agent_id=agent.id, allowed=True, amount=amount,
                  approval=approved.id)
            return
        appr = request_approval(s, agent.id, "large_payment", amount=amount, category=category)
        deny_msg = f"spend ${amount:.2f} >= approval threshold; approval #{appr.id} requested"
        audit(s, actor, f"spend:{category}", agent_id=agent.id, allowed=False, amount=amount, reason=deny_msg)
        raise ApprovalRequired(appr.id, deny_msg)
    audit(s, actor, f"spend:{category}", agent_id=agent.id, allowed=True, amount=amount)


def check_rate_limit(s, agent: Agent) -> None:
    calls = s.scalar(
        select(func.count(ApiUsage.id)).where(
            ApiUsage.agent_id == agent.id, ApiUsage.created_at >= now() - timedelta(hours=1)
        )
    )
    if calls >= LLM_CALLS_PER_HOUR:
        audit(s, "system", "rate_limit", agent_id=agent.id, allowed=False, calls=calls)
        raise LimitExceeded(f"LLM rate limit {LLM_CALLS_PER_HOUR}/h reached for {agent.uid}")


def request_approval(s, agent_id: int | None, action: str, *, amount: float = 0, **details) -> ApprovalRequest:
    """Create (or reuse an identical pending) approval request."""
    existing = s.scalars(
        select(ApprovalRequest).where(
            ApprovalRequest.agent_id == agent_id,
            ApprovalRequest.action == action,
            ApprovalRequest.status == "pending",
        )
    ).all()
    for a in existing:
        if a.details == details and abs(a.amount - amount) < 1e-9:
            return a
    risk = "high" if action in HIGH_RISK_ACTIONS else "medium"
    a = ApprovalRequest(agent_id=agent_id, action=action, risk=risk, amount=amount, details=details,
                        status="pending", created_at=now())
    durable_add(s, a)
    notify(s, f"Approval needed #{a.id}: {action} (agent {agent_id}, ${amount:.2f})", "warn")
    return a


def require_approval(s, agent_id: int | None, action: str, *, amount: float = 0, **details) -> ApprovalRequest:
    """Return an approved, unexecuted approval for this exact action, or raise ApprovalRequired."""
    approved = s.scalars(
        select(ApprovalRequest).where(
            ApprovalRequest.agent_id == agent_id,
            ApprovalRequest.action == action,
            ApprovalRequest.status == "approved",
        )
    ).all()
    for a in approved:
        if a.details == details:
            return a
    a = request_approval(s, agent_id, action, amount=amount, **details)
    raise ApprovalRequired(a.id, f"'{action}' requires owner approval (#{a.id})")


def mark_executed(s, approval: ApprovalRequest) -> None:
    approval.status = "executed"
    s.flush()
