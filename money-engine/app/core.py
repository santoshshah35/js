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
        s.add(p)
        s.flush()
    return p


def get_state(s) -> SystemState:
    st = s.get(SystemState, 1)
    if st is None:
        st = SystemState(id=1)
        s.add(st)
        s.flush()
    return st


def audit(s, actor: str, action: str, *, agent_id: int | None = None, allowed: bool = True, **details) -> None:
    durable_add(s, AuditLog(actor=actor, action=action, agent_id=agent_id, allowed=allowed, details=details))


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
