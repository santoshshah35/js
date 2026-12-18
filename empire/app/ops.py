"""Activity log + owner notifications."""
from __future__ import annotations

import logging

import httpx
from sqlalchemy.orm import Session

from app import config
from app.models import Event

log = logging.getLogger("empire")


def record(db: Session, type_: str, message: str, *, agent_id=None, business_id=None,
           level: str = "info", data: dict | None = None, notify: bool = False) -> Event:
    ev = Event(type=type_, message=message, agent_id=agent_id, business_id=business_id,
               level=level, data=data or {})
    db.add(ev)
    db.flush()
    getattr(log, "warning" if level == "warn" else level if level in ("info", "error") else "info")(
        "[%s] %s", type_, message)
    if notify or level == "error":
        send_notification(f"[{level.upper()}] {type_}: {message}")
    return ev


def send_notification(text: str) -> bool:
    """POST to a generic webhook (Slack/Discord/ntfy-compatible JSON). Best effort."""
    url = config.settings.notify_webhook_url
    if not url:
        return False
    try:
        httpx.post(url, json={"text": text, "content": text}, timeout=10)
        return True
    except Exception as exc:  # pragma: no cover - network
        log.warning("notification failed: %s", exc)
        return False
