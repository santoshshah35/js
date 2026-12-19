"""Shared helpers: policy/system state singletons, audit log, notifications."""
from __future__ import annotations

import logging

import httpx

from app import config
from app.db import durable_add
from app.models import AuditLog, Notification, Policy, SystemState

log = logging.getLogger("money_engine")


def get_policy(s) -> Policy:
    p = s.get(Policy, 1)
    if p is None:
        p = Policy(id=1)
        if config.settings.autonomy == "full":
            apply_full_autonomy_preset(p)
        s.add(p)
        s.flush()
    cap = config.settings.hard_daily_spend_cap
    if cap is not None and p.global_daily_spend_limit > cap:
        p.global_daily_spend_limit = cap  # the server-side cap always wins
    return p


def apply_full_autonomy_preset(p: Policy) -> None:
    """Hands-off operation: bigger network, no approval prompts for spending or spawning.
    Spending is still bounded by the daily limits, each agent's budget and HARD_DAILY_SPEND_CAP."""
    p.full_autonomy = True
    p.global_daily_spend_limit = config.settings.hard_daily_spend_cap or 20
    p.max_agents, p.max_depth, p.max_children_per_agent = 20, 3, 3
    p.spawn_cooldown_hours = 24
    p.new_agent_budget = 15


def get_state(s) -> SystemState:
    st = s.get(SystemState, 1)
    if st is None:
        st = SystemState(id=1)
        s.add(st)
        s.flush()
    return st


def audit(s, actor: str, action: str, *, agent_id: int | None = None, allowed: bool = True, **details) -> None:
    durable_add(s, AuditLog(actor=actor, action=action, agent_id=agent_id, allowed=allowed, details=details))


def activity(s, agent_id: int, kind: str, text: str, *, business_id: int | None = None,
             amount: float | None = None, simulated: bool = False) -> None:
    """Record what an agent just did, in plain words, for the live dashboard."""
    from app.models import Activity

    s.add(Activity(agent_id=agent_id, kind=kind, text=text[:500], business_id=business_id, amount=amount,
                   simulated=simulated))
    s.flush()


def notify(s, message: str, level: str = "info") -> None:
    n = Notification(level=level, message=message, delivered=False)
    log.log(logging.WARNING if level != "info" else logging.INFO, "[notify] %s", message)
    url = config.settings.notify_webhook_url
    if url:
        try:
            httpx.post(url, json={"text": f"[money-engine:{level}] {message}"}, timeout=5)
            n.delivered = True
        except httpx.HTTPError as e:  # never let notifications break the worker
            log.warning("notification webhook failed: %s", e)
    durable_add(s, n)
