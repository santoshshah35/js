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


def _db_url(url: str) -> str:
    """Hosting providers (Render, Heroku, ...) hand out postgres:// URLs; use the psycopg 3 driver."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def _float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


@dataclass
class Settings:
    mode: str = field(default_factory=lambda: _env("MODE", "development"))
    database_url: str = field(default_factory=lambda: _db_url(_env("DATABASE_URL", "sqlite:///./money_engine.db")))
    admin_token: str | None = field(default_factory=lambda: _env("ADMIN_TOKEN"))
    # Render sets RENDER_EXTERNAL_URL (https://<service>.onrender.com) automatically.
    public_base_url: str = field(default_factory=lambda: _env("PUBLIC_BASE_URL") or _env("RENDER_EXTERNAL_URL")
                                 or "http://localhost:8000")
    sites_dir: str = field(default_factory=lambda: _env("SITES_DIR", "./data/sites"))
    workspaces_dir: str = field(default_factory=lambda: _env("WORKSPACES_DIR", "./data/workspaces"))

    # LLM
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "anthropic"))  # anthropic|openai|mock
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "claude-opus-5-5"))
    llm_effort: str = field(default_factory=lambda: _env("LLM_EFFORT", "low"))
    # USD per 1M tokens, used for API cost tracking (set to your provider's price).
    # Gemini's free tier costs nothing, so its default price is 0; set these if you use a paid key.
    llm_input_price: float = field(default_factory=lambda: _float(
        "LLM_INPUT_PRICE_PER_MTOK", 0.0 if _env("LLM_PROVIDER") == "gemini" else 4.0))
    llm_output_price: float = field(default_factory=lambda: _float(
        "LLM_OUTPUT_PRICE_PER_MTOK", 0.0 if _env("LLM_PROVIDER") == "gemini" else 20.0))
    anthropic_api_key: str | None = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    openai_api_key: str | None = field(default_factory=lambda: _env("OPENAI_API_KEY"))
    gemini_api_key: str | None = field(default_factory=lambda: _env("GEMINI_API_KEY"))
    gemini_model: str | None = field(default_factory=lambda: _env("GEMINI_MODEL"))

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

    # Website hosting: "local" (served by this API at /s/<slug>/) or "cloudflare_pages"
    # "auto" picks cloudflare_pages when Cloudflare credentials are set, otherwise local.
    site_host: str = field(default_factory=lambda: _env("SITE_HOST", "auto"))
    cloudflare_api_token: str | None = field(default_factory=lambda: _env("CLOUDFLARE_API_TOKEN"))
    cloudflare_account_id: str | None = field(default_factory=lambda: _env("CLOUDFLARE_ACCOUNT_ID"))
    wrangler_cmd: str = field(default_factory=lambda: _env("WRANGLER_CMD", "npx --yes wrangler@4"))
    support_email: str | None = field(default_factory=lambda: _env("SUPPORT_EMAIL"))

    # Notifications (generic JSON webhook, e.g. Slack/Discord/n8n)
    notify_webhook_url: str | None = field(default_factory=lambda: _env("NOTIFY_WEBHOOK_URL"))

    # Worker
    tick_seconds: float = field(default_factory=lambda: _float("WORKER_TICK_SECONDS", 30))

    # AUTONOMY=full turns on full autonomy the first time the policy is created (dashboard can change it).
    autonomy: str = field(default_factory=lambda: _env("AUTONOMY", "supervised"))
    # Hard ceiling on total spending per day. Set it on the server; the dashboard cannot raise it.
    hard_daily_spend_cap: float | None = field(default_factory=lambda: float(_env("HARD_DAILY_SPEND_CAP"))
                                               if _env("HARD_DAILY_SPEND_CAP") else None)
    # Start a first agent automatically with this budget (USD) when none exists and an AI key is set.
    auto_start_budget: float = field(default_factory=lambda: _float("AUTO_START_BUDGET", 0))
    embedded_worker: bool = field(default_factory=lambda: _env("EMBEDDED_WORKER", "false").lower() == "true")

    def __post_init__(self):
        if self.site_host == "auto":
            self.site_host = "cloudflare_pages" if (self.cloudflare_api_token and self.cloudflare_account_id) else "local"

    def llm_ready(self) -> bool:
        return self.llm_provider == "mock" or bool(
            {"anthropic": self.anthropic_api_key, "openai": self.openai_api_key,
             "gemini": self.gemini_api_key}.get(self.llm_provider))

    @property
    def is_production(self) -> bool:
        return self.mode == "production"

    @property
    def api_is_public(self) -> bool:
        """True when PUBLIC_BASE_URL is an https URL the internet can reach (not localhost).
        Forms, checkout-click tracking and the post-payment download page need this."""
        u = self.public_base_url.lower()
        return u.startswith("https://") and not any(h in u for h in ("localhost", "127.0.0.1", "0.0.0.0"))

    def integration_status(self) -> dict[str, bool]:
        """Which integrations have credentials. Values are never exposed."""
        return {
            "anthropic": bool(self.anthropic_api_key),
            "openai": bool(self.openai_api_key),
            "gemini": bool(self.gemini_api_key),
            "stripe": bool(self.stripe_secret_key),
            "stripe_webhook": bool(self.stripe_webhook_secret),
            "smtp": bool(self.smtp_host and self.smtp_from),
            "notify_webhook": bool(self.notify_webhook_url),
            "admin_token": bool(self.admin_token),
            "cloudflare_pages": bool(self.cloudflare_api_token and self.cloudflare_account_id),
        }


settings = Settings()


def reload_settings() -> Settings:
    global settings
    settings = Settings()
    return settings
