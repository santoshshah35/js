"""Database schema. Works on PostgreSQL (production) and SQLite (dev/tests)."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Agent(Base):
    """A business-operating agent instance created from the agent template."""
    __tablename__ = "agents"
    id: Mapped[int] = mapped_column(primary_key=True)
    uid: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    depth: Mapped[int] = mapped_column(Integer, default=0)
    # active | paused | terminated | failed
    status: Mapped[str] = mapped_column(String(20), default="active")
    status_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # research | building | operating
    stage: Mapped[str] = mapped_column(String(20), default="research")
    objective: Mapped[str] = mapped_column(Text, default="Find and launch a low-capital online business that earns real revenue.")
    niche_hint: Mapped[str | None] = mapped_column(String(200), nullable=True)
    budget: Mapped[float] = mapped_column(Float, default=0.0)       # total budget allocated (USD)
    daily_spend_limit: Mapped[float] = mapped_column(Float, default=2.0)
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    workspace: Mapped[str | None] = mapped_column(String(300), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)

    parent = relationship("Agent", remote_side=[id])


class Opportunity(Base):
    __tablename__ = "opportunities"
    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id"))
    title: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(60))
    niche: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text)
    offer: Mapped[str] = mapped_column(Text, default="")
    price_usd: Mapped[float] = mapped_column(Float, default=0)
    scores: Mapped[dict] = mapped_column(JSON, default=dict)
    total_score: Mapped[float] = mapped_column(Float, default=0)
    # candidate | selected | rejected | duplicate
    status: Mapped[str] = mapped_column(String(20), default="candidate")
    simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Business(Base):
    __tablename__ = "businesses"
    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id"))
    opportunity_id: Mapped[int | None] = mapped_column(ForeignKey("opportunities.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(120), unique=True)
    niche: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(60))
    plan: Mapped[dict] = mapped_column(JSON, default=dict)
    price_usd: Mapped[float] = mapped_column(Float, default=0)
    # planned | site_published | live (accepting payment) | paused | closed
    status: Mapped[str] = mapped_column(String(20), default="planned")
    launch_steps: Mapped[dict] = mapped_column(JSON, default=dict)
    site_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    stripe_product_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    stripe_price_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    payment_link_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    payment_link_url: Mapped[str | None] = mapped_column(String(300), nullable=True)
    product_html: Mapped[str | None] = mapped_column(Text, nullable=True)  # the product buyers receive
    page_views: Mapped[int] = mapped_column(Integer, default=0)
    checkout_clicks: Mapped[int] = mapped_column(Integer, default=0)
    simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class ContentPiece(Base):
    __tablename__ = "content"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"))
    kind: Mapped[str] = mapped_column(String(30))  # seo_article | social_post | outreach_template
    title: Mapped[str] = mapped_column(String(250))
    slug: Mapped[str] = mapped_column(String(160))
    body: Mapped[str] = mapped_column(Text)
    published: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Lead(Base):
    """Prospects / customers. Only people who opted in (form) or were approved by the owner."""
    __tablename__ = "leads"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"))
    email: Mapped[str] = mapped_column(String(200))
    name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source: Mapped[str] = mapped_column(String(40))  # inbound_form | checkout | owner_import
    consent: Mapped[bool] = mapped_column(Boolean, default=False)
    stage: Mapped[str] = mapped_column(String(20), default="new")  # new|contacted|qualified|won|lost
    unsubscribed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Inquiry(Base):
    __tablename__ = "inquiries"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"))
    email: Mapped[str] = mapped_column(String(200))
    message: Mapped[str] = mapped_column(Text)
    reply: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open|answered|escalated
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Transaction(Base):
    """Single ledger. amount is always positive; kind decides the sign."""
    __tablename__ = "transactions"
    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_tx_source_external"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id"))
    business_id: Mapped[int | None] = mapped_column(ForeignKey("businesses.id"), nullable=True)
    # revenue | expense | refund | transfer_in | transfer_out
    kind: Mapped[str] = mapped_column(String(20))
    category: Mapped[str] = mapped_column(String(40))  # sale | llm_api | payment_fees | infra | profit_share ...
    amount: Mapped[float] = mapped_column(Float)
    currency: Mapped[str] = mapped_column(String(8), default="usd")
    source: Mapped[str] = mapped_column(String(30))  # stripe | llm | owner | system | simulation
    external_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    description: Mapped[str] = mapped_column(Text, default="")
    simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    flagged: Mapped[bool] = mapped_column(Boolean, default=False)
    flag_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Task(Base):
    """Persistent task queue (DB-backed; survives restarts)."""
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    role: Mapped[str] = mapped_column(String(30))
    kind: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|running|done|failed|cancelled
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    run_after: Mapped[datetime] = mapped_column(DateTime, default=now)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)


class AgentMemory(Base):
    __tablename__ = "agent_memory"
    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id"))
    key: Mapped[str] = mapped_column(String(80))
    value: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class ApprovalRequest(Base):
    __tablename__ = "approvals"
    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(60))
    risk: Mapped[str] = mapped_column(String(20))  # high | medium
    amount: Mapped[float] = mapped_column(Float, default=0)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|approved|rejected|executed
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    actor: Mapped[str] = mapped_column(String(60))
    agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    action: Mapped[str] = mapped_column(String(80))
    allowed: Mapped[bool] = mapped_column(Boolean, default=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class ApiUsage(Base):
    __tablename__ = "api_usage"
    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider: Mapped[str] = mapped_column(String(30))
    model: Mapped[str] = mapped_column(String(60))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost: Mapped[float] = mapped_column(Float, default=0)
    simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Policy(Base):
    """Single-row, dashboard-editable financial & expansion policy."""
    __tablename__ = "policy"
    id: Mapped[int] = mapped_column(primary_key=True)
    reinvest_pct: Mapped[float] = mapped_column(Float, default=50)
    operating_pct: Mapped[float] = mapped_column(Float, default=30)
    owner_pct: Mapped[float] = mapped_column(Float, default=20)
    new_agent_budget: Mapped[float] = mapped_column(Float, default=25)
    max_agents: Mapped[int] = mapped_column(Integer, default=5)
    max_depth: Mapped[int] = mapped_column(Integer, default=2)
    max_children_per_agent: Mapped[int] = mapped_column(Integer, default=2)
    spawn_cooldown_hours: Mapped[float] = mapped_column(Float, default=72)
    require_real_revenue_before_spawn: Mapped[bool] = mapped_column(Boolean, default=True)
    min_agent_profit_to_spawn: Mapped[float] = mapped_column(Float, default=50)
    parent_profit_share_pct: Mapped[float] = mapped_column(Float, default=20)
    global_daily_spend_limit: Mapped[float] = mapped_column(Float, default=10)
    approval_threshold: Mapped[float] = mapped_column(Float, default=20)
    loss_grace_days: Mapped[float] = mapped_column(Float, default=30)
    max_loss_per_agent: Mapped[float] = mapped_column(Float, default=25)
    max_consecutive_failures: Mapped[int] = mapped_column(Integer, default=5)
    autonomous_spawning: Mapped[bool] = mapped_column(Boolean, default=True)
    max_risk_score: Mapped[float] = mapped_column(Float, default=6)  # 0-10, higher = riskier
    # Full autonomy: no approval prompts for spending or spawning (limits and legal approvals still apply).
    full_autonomy: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)


class SystemState(Base):
    __tablename__ = "system_state"
    id: Mapped[int] = mapped_column(primary_key=True)
    kill_switch: Mapped[bool] = mapped_column(Boolean, default=False)
    kill_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    worker_heartbeat: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    worker_cycles: Mapped[int] = mapped_column(Integer, default=0)
    last_spawn_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    level: Mapped[str] = mapped_column(String(10))  # info|warn|error
    message: Mapped[str] = mapped_column(Text)
    delivered: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Activity(Base):
    """Plain-language log of what each agent did, shown live on the dashboard."""
    __tablename__ = "activity"
    id: Mapped[int] = mapped_column(primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id"))
    business_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str] = mapped_column(String(30))  # research|build|publish|marketing|sales|support|money|network|alert
    text: Mapped[str] = mapped_column(Text)
    amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Delivery(Base):
    """Product delivery by email, used when the post-payment page on this server isn't public."""
    __tablename__ = "deliveries"
    id: Mapped[int] = mapped_column(primary_key=True)
    business_id: Mapped[int] = mapped_column(ForeignKey("businesses.id"))
    checkout_session_id: Mapped[str] = mapped_column(String(120), unique=True)
    email: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | sent | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
