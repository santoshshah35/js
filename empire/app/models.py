"""Persistent state for every agent and business.

Every agent has its own row (identity, budget, permissions, workspace) and its
own memory rows. Every business has separate sales, expenses and metrics.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class Agent(Base):
    __tablename__ = "agents"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("agt"))
    name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(20))  # master|business|product|growth|sales|manager
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    business_id: Mapped[str | None] = mapped_column(ForeignKey("businesses.id", use_alter=True, name="fk_agents_business_id"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="active")  # active|paused|terminated
    objective: Mapped[str] = mapped_column(Text, default="")
    budget_limit_usd: Mapped[float] = mapped_column(Float, default=0.0)
    generation: Mapped[int] = mapped_column(Integer, default=0)
    permissions: Mapped[dict] = mapped_column(JSON, default=dict)
    config: Mapped[dict] = mapped_column(JSON, default=dict)  # inherited instructions/workflows
    workspace_path: Mapped[str] = mapped_column(String(400), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_heartbeat: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    parent = relationship("Agent", remote_side=[id], backref="children")


class Business(Base):
    __tablename__ = "businesses"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("biz"))
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"))
    parent_business_id: Mapped[str | None] = mapped_column(ForeignKey("businesses.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(120), default="(unnamed)")
    slug: Mapped[str | None] = mapped_column(String(80), unique=True, nullable=True)
    # researching|building|qa|launch_prep|awaiting_listing|live|paused|failed|terminated
    stage: Mapped[str] = mapped_column(String(30), default="researching")
    budget_limit_usd: Mapped[float] = mapped_column(Float, default=0.0)
    funded_from: Mapped[str] = mapped_column(String(20), default="owner_seed")  # owner_seed|reinvestment
    opportunity_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    brand: Mapped[dict] = mapped_column(JSON, default=dict)
    site: Mapped[dict] = mapped_column(JSON, default=dict)  # landing copy, variants, pricing
    stage_attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    launched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    paused_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class Evidence(Base):
    __tablename__ = "evidence"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("ev"))
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"))
    source: Mapped[str] = mapped_column(String(40))  # reddit|hackernews|stackexchange|google_suggest|web_search
    query: Mapped[str] = mapped_column(String(300))
    url: Mapped[str] = mapped_column(String(1000))
    title: Mapped[str] = mapped_column(String(500), default="")
    text: Mapped[str] = mapped_column(Text, default="")
    engagement: Mapped[int] = mapped_column(Integer, default=0)  # upvotes+comments etc.
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Opportunity(Base):
    __tablename__ = "opportunities"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("opp"))
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"))
    title: Mapped[str] = mapped_column(String(200))
    product_kind: Mapped[str] = mapped_column(String(40))
    concept: Mapped[str] = mapped_column(Text)
    audience: Mapped[str] = mapped_column(Text)
    problem: Mapped[str] = mapped_column(Text)
    evidence_ids: Mapped[list] = mapped_column(JSON, default=list)
    evidence_summary: Mapped[str] = mapped_column(Text, default="")
    competitors: Mapped[list] = mapped_column(JSON, default=list)
    price_usd: Mapped[float] = mapped_column(Float, default=0.0)
    revenue_model: Mapped[str] = mapped_column(String(200), default="one-time purchase")
    acquisition: Mapped[str] = mapped_column(Text, default="")
    dev_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    time_to_launch_days: Mapped[float] = mapped_column(Float, default=0.0)
    risks: Mapped[str] = mapped_column(Text, default="")
    advantage: Mapped[str] = mapped_column(Text, default="")
    next_action: Mapped[str] = mapped_column(Text, default="")
    keywords: Mapped[list] = mapped_column(JSON, default=list)
    score: Mapped[float] = mapped_column(Float, default=0.0)
    score_breakdown: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="candidate")  # candidate|selected|rejected
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Product(Base):
    __tablename__ = "products"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("prd"))
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id"))
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(40))
    version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft|qa_failed|ready|published
    spec: Mapped[dict] = mapped_column(JSON, default=dict)
    files: Mapped[list] = mapped_column(JSON, default=list)
    bundle_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    bundle_data: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)  # survives ephemeral disks
    qa_report: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Listing(Base):
    __tablename__ = "listings"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("lst"))
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id"))
    provider: Mapped[str] = mapped_column(String(30))  # gumroad|lemonsqueezy
    external_product_id: Mapped[str] = mapped_column(String(200))
    checkout_url: Mapped[str] = mapped_column(String(1000))
    price_cents: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    status: Mapped[str] = mapped_column(String(20), default="unverified")  # unverified|verified
    verification: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Sale(Base):
    __tablename__ = "sales"
    __table_args__ = (UniqueConstraint("provider", "external_id", name="uq_sale_provider_ext"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("sale"))
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id"))
    provider: Mapped[str] = mapped_column(String(30))
    external_id: Mapped[str] = mapped_column(String(200))
    amount_cents: Mapped[int] = mapped_column(Integer)  # gross paid by customer
    fee_cents: Mapped[int] = mapped_column(Integer, default=0)
    fee_is_estimate: Mapped[bool] = mapped_column(Boolean, default=True)
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    refunded: Mapped[bool] = mapped_column(Boolean, default=False)
    is_test: Mapped[bool] = mapped_column(Boolean, default=False)
    verified_via: Mapped[str] = mapped_column(String(30))  # webhook_signature|api_sync|owner_manual
    customer_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    raw: Mapped[dict] = mapped_column(JSON, default=dict)


class Expense(Base):
    __tablename__ = "expenses"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("exp"))
    business_id: Mapped[str | None] = mapped_column(ForeignKey("businesses.id"), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    category: Mapped[str] = mapped_column(String(20))  # api|hosting|marketing|domain|tools|other
    amount_usd: Mapped[float] = mapped_column(Float)
    description: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(20), default="metered")  # metered|owner_manual|allocated
    meta: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CapitalGrant(Base):
    """Money moved out of a business's reinvestment pool to fund a child agent."""
    __tablename__ = "capital_grants"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("cap"))
    from_business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id"))
    to_agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"))
    amount_usd: Mapped[float] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Memory(Base):
    __tablename__ = "memories"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("mem"))
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"))
    business_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    kind: Mapped[str] = mapped_column(String(20))  # lesson|failure|experiment|playbook|fact
    topic: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text)
    outcome: Mapped[str | None] = mapped_column(String(20), nullable=True)  # worked|failed|inconclusive
    weight: Mapped[float] = mapped_column(Float, default=1.0)
    inherited_from: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("tsk"))
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    business_id: Mapped[str | None] = mapped_column(ForeignKey("businesses.id"), nullable=True)
    kind: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|running|done|failed|blocked
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    run_after: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("apr"))
    business_id: Mapped[str | None] = mapped_column(ForeignKey("businesses.id"), nullable=True)
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    kind: Mapped[str] = mapped_column(String(40))  # create_listing|publish_external|spend|confirm_provider
    title: Mapped[str] = mapped_column(String(300))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|approved|rejected|consumed
    response: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    agent_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    business_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    level: Mapped[str] = mapped_column(String(10), default="info")
    type: Mapped[str] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(Text)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PageView(Base):
    __tablename__ = "pageviews"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id"))
    kind: Mapped[str] = mapped_column(String(20))  # view|checkout_click|lead
    path: Mapped[str] = mapped_column(String(300), default="/")
    variant: Mapped[str | None] = mapped_column(String(10), nullable=True)
    referrer: Mapped[str | None] = mapped_column(String(500), nullable=True)
    utm_source: Mapped[str | None] = mapped_column(String(100), nullable=True)
    visitor_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_bot: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Lead(Base):
    __tablename__ = "leads"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("lead"))
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id"))
    email: Mapped[str] = mapped_column(String(320))
    consent_text: Mapped[str] = mapped_column(Text)
    unsubscribed: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("business_id", "email", name="uq_lead_email"),)


class ContentPiece(Base):
    __tablename__ = "content"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: new_id("cnt"))
    business_id: Mapped[str] = mapped_column(ForeignKey("businesses.id"))
    kind: Mapped[str] = mapped_column(String(20))  # article|social_post|email|community_reply
    channel: Mapped[str] = mapped_column(String(40))  # site|x|linkedin|reddit|email
    slug: Mapped[str | None] = mapped_column(String(120), nullable=True)
    title: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    keyword: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(String(30))  # published|needs_approval|rejected
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SystemConfig(Base):
    __tablename__ = "system_config"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
