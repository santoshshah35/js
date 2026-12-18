"""Owner-tunable policy, stored in the DB.

Agents may READ policy; only owner-authenticated routes call ``set_policy``.
Every value is clamped to the hard caps in ``config.Settings`` so even the
owner UI cannot exceed the env-level safety limits.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from app import config
from app.models import SystemConfig

DEFAULTS: dict = {
    "kill_switch": False,              # emergency stop: worker does nothing but heartbeat
    "autonomous_expansion": True,      # factory may spawn child agents
    "reinvest_pct": 50.0,
    "reserve_pct": 30.0,
    "owner_pct": 20.0,
    "seed_budget_usd": 15.0,           # owner-approved budget for the very first business agent
    "auto_start_first_business": False,  # owner must flip this during initial configuration
    "child_budget_usd": 10.0,
    "max_agents": 10,                  # business agents (role agents not counted)
    "max_generation": 3,
    "min_real_sales_to_expand": 1,
    "min_net_profit_to_expand_usd": 20.0,
    "daily_api_cap_usd": 5.0,
    "opportunity_min_score": 55.0,
    "min_evidence_per_opportunity": 3,
    "pause_after_days_without_sale": 45,
    "pause_if_net_loss_exceeds_usd": 15.0,
    "articles_per_week": 2,
    "require_approval_social_posts": True,
}

_CLAMPS = {
    "max_agents": lambda v, s: min(int(v), s.hard_max_agents),
    "max_generation": lambda v, s: min(int(v), s.hard_max_generation),
    "daily_api_cap_usd": lambda v, s: min(float(v), s.hard_daily_api_usd),
    "child_budget_usd": lambda v, s: min(float(v), s.hard_max_child_budget_usd),
    "seed_budget_usd": lambda v, s: min(float(v), s.hard_max_child_budget_usd * 2),
}


def get_policy(db: Session) -> dict:
    rows = {r.key: r.value.get("v") for r in db.query(SystemConfig).all()}
    merged = {**DEFAULTS, **{k: v for k, v in rows.items() if k in DEFAULTS}}
    s = config.settings
    for key, clamp in _CLAMPS.items():
        merged[key] = clamp(merged[key], s)
    return merged


def set_policy(db: Session, updates: dict) -> dict:
    """Owner-only. Validates types and the allocation split."""
    current = get_policy(db)
    clean = {}
    for key, value in updates.items():
        if key not in DEFAULTS:
            raise ValueError(f"unknown policy key: {key}")
        default = DEFAULTS[key]
        if isinstance(default, bool):
            value = value if isinstance(value, bool) else str(value).lower() in ("1", "true", "on", "yes")
        elif isinstance(default, int):
            value = int(value)
        elif isinstance(default, float):
            value = float(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value < 0:
            raise ValueError(f"{key} must be >= 0")
        clean[key] = value
    merged = {**current, **clean}
    total = merged["reinvest_pct"] + merged["reserve_pct"] + merged["owner_pct"]
    if abs(total - 100.0) > 0.01:
        raise ValueError(f"reinvest/reserve/owner percentages must sum to 100 (got {total})")
    for key, value in clean.items():
        row = db.get(SystemConfig, key)
        if row:
            row.value = {"v": value}
        else:
            db.add(SystemConfig(key=key, value={"v": value}))
    db.flush()
    return get_policy(db)
