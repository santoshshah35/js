"""Runtime configuration. Every secret comes from the environment only — never the DB.

MODE controls whether simulated components are allowed:
  * development – mock LLM and simulated sales are allowed; every simulated
    record is flagged ``simulated=True`` and labelled in the dashboard.
  * production  – mock/simulated components refuse to run; revenue can only
    come from a real payment provider (Stripe) or an owner-entered record.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str | None = None) -> str | None:
    v = os.getenv(name)
    return v if v not in (None, "") else default


def _float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


@dataclass
class Settings:
    mode: str = field(default_factory=lambda: _env("MODE", "development"))
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL", "sqlite:///./money_engine.db"))
    admin_token: str | None = field(default_factory=lambda: _env("ADMIN_TOKEN"))
    public_base_url: str = field(default_factory=lambda: _env("PUBLIC_BASE_URL", "http://localhost:8000"))
    sites_dir: str = field(default_factory=lambda: _env("SITES_DIR", "./data/sites"))
    workspaces_dir: str = field(default_factory=lambda: _env("WORKSPACES_DIR", "./data/workspaces"))

    # LLM
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "anthropic"))  # anthropic|openai|mock
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "claude-opus-5-5"))
    llm_effort: str = field(default_factory=lambda: _env("LLM_EFFORT", "low"))
    # USD per 1M tokens, used for API cost tracking (set to your provider's price).
    llm_input_price: float = field(default_factory=lambda: _float("LLM_INPUT_PRICE_PER_MTOK", 4.0))
    llm_output_price: float = field(default_factory=lambda: _float("LLM_OUTPUT_PRICE_PER_MTOK", 20.0))
    anthropic_api_key: str | None = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    openai_api_key: str | None = field(default_factory=lambda: _env("OPENAI_API_KEY"))

    # Payments
    stripe_secret_key: str | None = field(default_factory=lambda: _env("STRIPE_SECRET_KEY"))
    stripe_webhook_secret: str | None = field(default_factory=lambda: _env("STRIPE_WEBHOOK_SECRET"))

    # Email (SMTP)
    smtp_host: str | None = field(default_factory=lambda: _env("SMTP_HOST"))
    smtp_port: int = field(default_factory=lambda: int(_env("SMTP_PORT", "587")))
    smtp_user: str | None = field(default_factory=lambda: _env("SMTP_USER"))
    smtp_password: str | None = field(default_factory=lambda: _env("SMTP_PASSWORD"))
    smtp_from: str | None = field(default_factory=lambda: _env("SMTP_FROM"))
    business_postal_address: str | None = field(default_factory=lambda: _env("BUSINESS_POSTAL_ADDRESS"))

    # Notifications (generic JSON webhook, e.g. Slack/Discord/n8n)
    notify_webhook_url: str | None = field(default_factory=lambda: _env("NOTIFY_WEBHOOK_URL"))

    # Worker
    tick_seconds: float = field(default_factory=lambda: _float("WORKER_TICK_SECONDS", 30))

    @property
    def is_production(self) -> bool:
        return self.mode == "production"

    def integration_status(self) -> dict[str, bool]:
        """Which integrations have credentials. Values are never exposed."""
        return {
            "anthropic": bool(self.anthropic_api_key),
            "openai": bool(self.openai_api_key),
            "stripe": bool(self.stripe_secret_key),
            "stripe_webhook": bool(self.stripe_webhook_secret),
            "smtp": bool(self.smtp_host and self.smtp_from),
            "notify_webhook": bool(self.notify_webhook_url),
            "admin_token": bool(self.admin_token),
        }


settings = Settings()


def reload_settings() -> Settings:
    global settings
    settings = Settings()
    return settings
