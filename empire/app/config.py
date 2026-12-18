"""Static configuration loaded from environment variables.

Two layers of configuration exist:

* ``Settings`` (this file) -- infrastructure, credentials and hard safety caps.
  Read once from the environment. Agents can never change these.
* ``SystemConfig`` rows in the database -- owner-tunable policy (reinvestment
  percentages, expansion toggle, budgets). Only owner-authenticated API routes
  write them; agent code reads them through ``app.policy``.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


def _int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _bool(name: str, default: bool) -> bool:
    return (_env(name, "1" if default else "0") or "").lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    # --- infrastructure -------------------------------------------------
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL", "sqlite:///./data/empire.db"))
    redis_url: str | None = field(default_factory=lambda: _env("REDIS_URL"))
    data_dir: Path = field(default_factory=lambda: Path(_env("DATA_DIR", "./data")))
    public_base_url: str = field(default_factory=lambda: _env("PUBLIC_BASE_URL", "http://localhost:8000"))
    # Where the public storefront sites live. "server": served by the API at /s/<slug>/.
    # "github": exported as static files to GitHub Pages (no webhooks; sales arrive by API sync).
    deploy_mode: str = field(default_factory=lambda: _env("DEPLOY_MODE", "server"))
    site_base_url: str = field(default_factory=lambda: _env("SITE_BASE_URL", ""))
    owner_password: str | None = field(default_factory=lambda: _env("OWNER_PASSWORD"))
    owner_country: str = field(default_factory=lambda: _env("OWNER_COUNTRY", "NP"))
    notify_webhook_url: str | None = field(default_factory=lambda: _env("NOTIFY_WEBHOOK_URL"))
    worker_interval_seconds: int = field(default_factory=lambda: _int("WORKER_INTERVAL_SECONDS", 60))

    # --- AI model -------------------------------------------------------
    anthropic_api_key: str | None = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "claude-opus-5-5"))
    llm_effort: str = field(default_factory=lambda: _env("LLM_EFFORT", "medium"))
    research_web_search: bool = field(default_factory=lambda: _bool("RESEARCH_WEB_SEARCH", True))

    # --- payment providers ----------------------------------------------
    gumroad_access_token: str | None = field(default_factory=lambda: _env("GUMROAD_ACCESS_TOKEN"))
    gumroad_seller_id: str | None = field(default_factory=lambda: _env("GUMROAD_SELLER_ID"))
    gumroad_ping_secret: str | None = field(default_factory=lambda: _env("GUMROAD_PING_SECRET"))
    gumroad_fee_pct: float = field(default_factory=lambda: _float("GUMROAD_FEE_PCT", 10.0))
    gumroad_fee_fixed_cents: int = field(default_factory=lambda: _int("GUMROAD_FEE_FIXED_CENTS", 50))
    lemonsqueezy_api_key: str | None = field(default_factory=lambda: _env("LEMONSQUEEZY_API_KEY"))
    lemonsqueezy_store_id: str | None = field(default_factory=lambda: _env("LEMONSQUEEZY_STORE_ID"))
    lemonsqueezy_webhook_secret: str | None = field(default_factory=lambda: _env("LEMONSQUEEZY_WEBHOOK_SECRET"))
    lemonsqueezy_fee_pct: float = field(default_factory=lambda: _float("LEMONSQUEEZY_FEE_PCT", 5.0))
    lemonsqueezy_fee_fixed_cents: int = field(default_factory=lambda: _int("LEMONSQUEEZY_FEE_FIXED_CENTS", 50))

    # --- hard safety caps (env only; never writable by agents or the API) --
    hard_max_agents: int = field(default_factory=lambda: _int("HARD_MAX_AGENTS", 25))
    hard_max_generation: int = field(default_factory=lambda: _int("HARD_MAX_GENERATION", 4))
    hard_daily_api_usd: float = field(default_factory=lambda: _float("HARD_DAILY_API_USD", 20.0))
    hard_max_child_budget_usd: float = field(default_factory=lambda: _float("HARD_MAX_CHILD_BUDGET_USD", 50.0))
    hosting_monthly_usd: float = field(default_factory=lambda: _float("HOSTING_MONTHLY_USD", 0.0))

    @property
    def webhooks_enabled(self) -> bool:
        return self.deploy_mode != "github"

    def site_url(self, slug: str) -> str:
        if self.deploy_mode == "github" and self.site_base_url:
            return f"{self.site_base_url.rstrip('/')}/{slug}/"
        return f"{self.public_base_url.rstrip('/')}/s/{slug}/"

    def workspace(self, *parts: str) -> Path:
        path = self.data_dir.joinpath("workspaces", *parts)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def missing_credentials(self) -> list[dict]:
        """Human-readable list of integrations that cannot run yet."""
        out = []
        if not self.anthropic_api_key:
            out.append({"name": "ANTHROPIC_API_KEY", "blocks": "research synthesis, product creation, QA review, marketing content"})
        if not (self.gumroad_access_token or self.lemonsqueezy_api_key):
            out.append({"name": "GUMROAD_ACCESS_TOKEN or LEMONSQUEEZY_API_KEY", "blocks": "listing verification and sales sync"})
        if self.webhooks_enabled and not (self.gumroad_ping_secret or self.lemonsqueezy_webhook_secret):
            out.append({"name": "GUMROAD_PING_SECRET or LEMONSQUEEZY_WEBHOOK_SECRET", "blocks": "real-time sale webhooks"})
        if not self.owner_password:
            out.append({"name": "OWNER_PASSWORD", "blocks": "dashboard login (a random one is generated per boot)"})
        if not self.notify_webhook_url:
            out.append({"name": "NOTIFY_WEBHOOK_URL", "blocks": "error/approval notifications (optional)"})
        return out


settings = Settings()


def reload_settings() -> Settings:
    global settings
    settings = Settings()
    return settings
