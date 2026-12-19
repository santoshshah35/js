"""FastAPI app: owner dashboard API, public business sites, Stripe webhook."""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
import os
from collections import defaultdict
from datetime import timedelta

from html import escape as html_escape

from fastapi import Depends, FastAPI, Form, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app import config
from app.agents import factory
from app.agents.ceo import enqueue
from app.core import activity, audit, get_policy, get_state, notify
from app.db import init_engine, session_scope
from app.finance import agent_pnl, record, totals, treasury
from app.integrations import sites, stripe_client
from app.models import (
    Agent, ApiUsage, ApprovalRequest, AuditLog, Business, ContentPiece, Inquiry, Lead, Notification,
    Opportunity, Task, Transaction, now,
)
from app.safety import ApprovalRequired, SafetyError

log = logging.getLogger("money_engine.api")
PIXEL = bytes.fromhex("47494638396101000100800000000000ffffff21f90401000000002c00000000010001000002024401003b")
STATIC = os.path.join(os.path.dirname(__file__), "static")


def create_app() -> FastAPI:
    st = config.settings
    if st.is_production and not st.admin_token:
        raise RuntimeError("ADMIN_TOKEN must be set in production mode")
    init_engine()
    app = FastAPI(title="AI Money Engine", version="0.1.0", lifespan=_lifespan)
    _routes(app)
    return app


@asynccontextmanager
async def _lifespan(_app):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    _rebuild_local_sites()
    stop = None
    if config.settings.embedded_worker:
        from app.worker import start_in_background

        stop = start_in_background()
    yield
    if stop:
        stop.set()


def _rebuild_local_sites() -> None:
    """Locally hosted pages live on disk; hosts like Render start with an empty disk after each deploy,
    so regenerate them from the database."""
    if config.settings.site_host != "local":
        return
    from app.integrations import hosting

    with session_scope() as s:
        for b in s.scalars(select(Business).where(Business.site_url.is_not(None))):
            try:
                hosting.publish_site(s, b)
            except Exception:  # noqa: BLE001 — one broken site must not stop the server
                log.exception("could not rebuild site %s", b.slug)


def require_admin(authorization: str | None = Header(default=None)):
    token = config.settings.admin_token
    if not token:
        return  # development without a token: open (dashboard shows a warning)
    if authorization != f"Bearer {token}":
        raise HTTPException(401, "invalid or missing admin token")


def _row(o, *fields):
    return {f: getattr(o, f) for f in fields}


class AgentIn(BaseModel):
    name: str = "root"
    budget: float = Field(10, ge=0, le=10_000)
    niche_hint: str | None = None
    objective: str | None = None
    daily_spend_limit: float = Field(2, ge=0, le=1000)


class AgentPatch(BaseModel):
    budget: float | None = Field(None, ge=0, le=10_000)
    daily_spend_limit: float | None = Field(None, ge=0, le=1000)
    niche_hint: str | None = None
    objective: str | None = None


class PolicyIn(BaseModel):
    reinvest_pct: float | None = Field(None, ge=0, le=100)
    operating_pct: float | None = Field(None, ge=0, le=100)
    owner_pct: float | None = Field(None, ge=0, le=100)
    new_agent_budget: float | None = Field(None, ge=0)
    max_agents: int | None = Field(None, ge=1, le=1000)
    max_depth: int | None = Field(None, ge=0, le=10)
    max_children_per_agent: int | None = Field(None, ge=0, le=50)
    spawn_cooldown_hours: float | None = Field(None, ge=0)
    require_real_revenue_before_spawn: bool | None = None
    min_agent_profit_to_spawn: float | None = None
    parent_profit_share_pct: float | None = Field(None, ge=0, le=100)
    global_daily_spend_limit: float | None = Field(None, ge=0)
    approval_threshold: float | None = Field(None, ge=0)
    loss_grace_days: float | None = Field(None, ge=0)
    max_loss_per_agent: float | None = Field(None, ge=0)
    max_consecutive_failures: int | None = Field(None, ge=1)
    autonomous_spawning: bool | None = None
    max_risk_score: float | None = Field(None, ge=0, le=10)
    full_autonomy: bool | None = None


class ManualTx(BaseModel):
    agent_id: int
    kind: str = Field(pattern="^(revenue|expense|refund)$")
    category: str = "manual"
    amount: float = Field(gt=0)
    business_id: int | None = None
    description: str = ""
    reference: str = Field(min_length=3, description="Invoice/receipt id, used for de-duplication")


class KillIn(BaseModel):
    active: bool
    reason: str = ""


class LeadsIn(BaseModel):
    business_id: int
    emails: list[str]


def _routes(app: FastAPI) -> None:
    admin = [Depends(require_admin)]

    # ------------------------------------------------------------ health & dashboard
    def _health(s) -> dict:
        stt = get_state(s)
        age = (now() - stt.worker_heartbeat).total_seconds() if stt.worker_heartbeat else None
        stale = age is None or age > max(120, config.settings.tick_seconds * 4)
        return {"status": "ok", "mode": config.settings.mode, "kill_switch": stt.kill_switch,
                "worker_heartbeat_age_s": age, "worker_ok": not stale, "worker_cycles": stt.worker_cycles}

    @app.get("/health")
    def health():
        with session_scope() as s:
            return _health(s)

    @app.get("/", response_class=HTMLResponse)
    def dashboard():
        return FileResponse(os.path.join(STATIC, "dashboard.html"))

    # ------------------------------------------------------------ overview
    @app.get("/api/overview", dependencies=admin)
    def overview():
        with session_scope() as s:
            status_counts = dict(s.execute(select(Agent.status, func.count()).group_by(Agent.status)).all())
            biz_counts = dict(s.execute(select(Business.status, func.count()).group_by(Business.status)).all())
            spawned = s.scalar(select(func.count(Agent.id)).where(Agent.parent_id.is_not(None)))
            tasks = dict(s.execute(select(Task.status, func.count()).group_by(Task.status)).all())
            sim = s.scalar(select(func.count(Transaction.id)).where(Transaction.simulated.is_(True)))
            stt = get_state(s)
            return {
                "mode": config.settings.mode, "llm_provider": config.settings.llm_provider,
                "agents": status_counts, "active_agents": status_counts.get("active", 0),
                "businesses": biz_counts, "total_businesses": sum(biz_counts.values()),
                "agents_spawned": spawned, "treasury": treasury(s), "tasks": tasks,
                "simulated_transactions": sim, "kill_switch": stt.kill_switch, "kill_reason": stt.kill_reason,
                "integrations": config.settings.integration_status(),
                "pending_approvals": s.scalar(select(func.count(ApprovalRequest.id))
                                              .where(ApprovalRequest.status == "pending")),
                "llm_usage": {"calls": s.scalar(select(func.count(ApiUsage.id))),
                              "cost": float(s.scalar(select(func.coalesce(func.sum(ApiUsage.cost), 0.0))))},
                "health": _health(s),
            }

    @app.get("/api/live", dependencies=admin)
    def live_view():
        from app.live import live

        with session_scope() as s:
            return live(s)

    @app.get("/api/activity", dependencies=admin)
    def activity_feed(limit: int = 30):
        from app.live import recent_feed

        with session_scope() as s:
            return recent_feed(s, limit)

    @app.get("/api/timeseries", dependencies=admin)
    def timeseries(days: int = 30):
        with session_scope() as s:
            since = now() - timedelta(days=days)
            q = select(Transaction).where(Transaction.created_at >= since,
                                          Transaction.kind.in_(["revenue", "expense", "refund"]))
            if config.settings.is_production:
                q = q.where(Transaction.simulated.is_(False))
            buckets = defaultdict(lambda: {"revenue": 0.0, "expenses": 0.0})
            for tx in s.scalars(q):
                d = tx.created_at.date().isoformat()
                if tx.kind == "revenue":
                    buckets[d]["revenue"] += tx.amount
                else:
                    buckets[d]["expenses"] += tx.amount
            out = []
            for i in range(days, -1, -1):
                d = (now() - timedelta(days=i)).date().isoformat()
                b = buckets.get(d, {"revenue": 0.0, "expenses": 0.0})
                out.append({"date": d, **b, "profit": b["revenue"] - b["expenses"]})
            return out

    # ------------------------------------------------------------ agents
    def _agent_json(s, a: Agent) -> dict:
        pnl = agent_pnl(s, a.id)
        ok, reasons = factory.spawn_eligibility(s, a)
        return {**_row(a, "id", "uid", "name", "parent_id", "depth", "status", "status_reason", "stage",
                       "objective", "niche_hint", "budget", "daily_spend_limit", "consecutive_failures",
                       "last_run_at", "created_at"),
                "pnl": pnl, "can_spawn": ok, "spawn_blockers": reasons,
                "businesses": s.scalar(select(func.count(Business.id)).where(Business.agent_id == a.id))}

    @app.get("/api/agents", dependencies=admin)
    def agents():
        with session_scope() as s:
            rows = [_agent_json(s, a) for a in s.scalars(select(Agent).order_by(Agent.id))]
            for rank, r in enumerate(sorted(rows, key=lambda r: r["pnl"]["operating_profit"], reverse=True), 1):
                r["rank"] = rank
            return rows

    @app.post("/api/agents", dependencies=admin)
    def create_root(body: AgentIn):
        st = config.settings
        if st.is_production and not st.llm_ready():
            raise HTTPException(400, f"Add the {st.llm_provider.upper()}_API_KEY environment variable first: "
                                     "agents can't think without it.")
        with session_scope() as s:
            a = factory.create_agent(s, name=body.name, budget=body.budget, niche_hint=body.niche_hint,
                                     objective=body.objective, overrides={"daily_spend_limit": body.daily_spend_limit})
            audit(s, "owner", "create_root_agent", agent_id=a.id, budget=body.budget)
            return _agent_json(s, a)

    @app.patch("/api/agents/{agent_id}", dependencies=admin)
    def configure(agent_id: int, body: AgentPatch):
        with session_scope() as s:
            a = s.get(Agent, agent_id) or _404()
            for k, v in body.model_dump(exclude_none=True).items():
                setattr(a, k, v)
            audit(s, "owner", "configure_agent", agent_id=a.id, **body.model_dump(exclude_none=True))
            return _agent_json(s, a)

    @app.post("/api/agents/{agent_id}/{action}", dependencies=admin)
    def agent_action(agent_id: int, action: str):
        with session_scope() as s:
            a = s.get(Agent, agent_id) or _404()
            if action == "pause":
                a.status, a.status_reason = "paused", "paused by owner"
            elif action == "resume":
                if a.status == "terminated":
                    raise HTTPException(400, "terminated agents cannot be resumed")
                a.status, a.status_reason, a.consecutive_failures = "active", None, 0
            elif action == "terminate":
                a.status, a.status_reason = "terminated", "terminated by owner"
                for t in s.scalars(select(Task).where(Task.agent_id == a.id, Task.status == "pending")):
                    t.status = "cancelled"
            elif action == "spawn":
                try:
                    child = factory.spawn(s, a, actor="owner")
                except ApprovalRequired as e:
                    return {"spawned": None, "approval_required": e.approval_id}
                ok, reasons = factory.spawn_eligibility(s, a)
                return {"spawned": child.uid if child else None, "blockers": reasons if not child else []}
            elif action == "run":
                kind = {"research": ("research", "find_opportunities"),
                        "building": ("builder", "launch_business")}.get(a.stage, ("finance", "sync_finance"))
                return {"task": enqueue(s, a.id, *kind).id}
            else:
                raise HTTPException(404, "unknown action")
            audit(s, "owner", f"agent_{action}", agent_id=a.id)
            return _agent_json(s, a)

    # ------------------------------------------------------------ lists
    @app.get("/api/businesses", dependencies=admin)
    def businesses():
        with session_scope() as s:
            out = []
            for b in s.scalars(select(Business).order_by(Business.id.desc())):
                rev = float(s.scalar(select(func.coalesce(func.sum(Transaction.amount), 0.0)).where(
                    Transaction.business_id == b.id, Transaction.kind == "revenue")))
                out.append({**_row(b, "id", "agent_id", "name", "slug", "niche", "category", "status", "price_usd",
                                   "site_url", "payment_link_url", "page_views", "checkout_clicks", "simulated",
                                   "launch_steps", "created_at"), "revenue": rev,
                            "articles": s.scalar(select(func.count(ContentPiece.id))
                                                 .where(ContentPiece.business_id == b.id))})
            return out

    @app.get("/api/opportunities", dependencies=admin)
    def opportunities(limit: int = 50):
        with session_scope() as s:
            return [_row(o, "id", "agent_id", "title", "category", "niche", "price_usd", "total_score", "status",
                         "scores", "simulated", "created_at")
                    for o in s.scalars(select(Opportunity).order_by(Opportunity.id.desc()).limit(limit))]

    @app.get("/api/tasks", dependencies=admin)
    def tasks(limit: int = 100):
        with session_scope() as s:
            return [_row(t, "id", "agent_id", "role", "kind", "status", "attempts", "last_error", "result",
                         "run_after", "updated_at")
                    for t in s.scalars(select(Task).order_by(Task.id.desc()).limit(limit))]

    @app.get("/api/transactions", dependencies=admin)
    def transactions(limit: int = 100):
        with session_scope() as s:
            return [_row(t, "id", "agent_id", "business_id", "kind", "category", "amount", "source",
                         "external_id", "description", "simulated", "flagged", "flag_reason", "created_at")
                    for t in s.scalars(select(Transaction).order_by(Transaction.id.desc()).limit(limit))]

    @app.post("/api/transactions/manual", dependencies=admin)
    def manual_tx(body: ManualTx):
        """Owner-entered real income/expense (e.g. hosting bill, a bank transfer from a client)."""
        with session_scope() as s:
            s.get(Agent, body.agent_id) or _404()
            tx = record(s, agent_id=body.agent_id, business_id=body.business_id, kind=body.kind,
                        category=body.category, amount=body.amount, source="owner",
                        external_id=body.reference, description=body.description)
            if tx is None:
                raise HTTPException(409, "duplicate reference")
            return {"id": tx.id}

    @app.get("/api/approvals", dependencies=admin)
    def approvals():
        with session_scope() as s:
            return [_row(a, "id", "agent_id", "action", "risk", "amount", "details", "status", "created_at")
                    for a in s.scalars(select(ApprovalRequest).order_by(ApprovalRequest.id.desc()).limit(100))]

    @app.post("/api/approvals/{aid}/{decision}", dependencies=admin)
    def decide(aid: int, decision: str):
        if decision not in ("approve", "reject"):
            raise HTTPException(404)
        with session_scope() as s:
            a = s.get(ApprovalRequest, aid) or _404()
            if a.status != "pending":
                raise HTTPException(400, f"already {a.status}")
            a.status, a.decided_at = ("approved" if decision == "approve" else "rejected"), now()
            audit(s, "owner", f"approval_{decision}", agent_id=a.agent_id, approval=a.id, action=a.action)
            result = None
            if a.status == "approved" and a.action == "spawn_agent_over_threshold":
                parent = s.get(Agent, a.agent_id)
                pol = get_policy(s)
                ok, reasons = factory.spawn_eligibility(s, parent)
                if not ok:
                    raise HTTPException(409, f"spawn no longer allowed: {reasons}")
                saved = pol.approval_threshold
                pol.approval_threshold = float("inf")  # this one spawn is owner-approved
                try:
                    child = factory.spawn(s, parent, actor="owner")
                finally:
                    pol.approval_threshold = saved
                a.status, result = "executed", child.uid if child else None
            return {"status": a.status, "spawned": result}

    @app.get("/api/audit", dependencies=admin)
    def audit_log(limit: int = 100):
        with session_scope() as s:
            return [_row(a, "id", "actor", "agent_id", "action", "allowed", "details", "created_at")
                    for a in s.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit))]

    @app.get("/api/notifications", dependencies=admin)
    def notifications(limit: int = 50):
        with session_scope() as s:
            return [_row(n, "id", "level", "message", "created_at")
                    for n in s.scalars(select(Notification).order_by(Notification.id.desc()).limit(limit))]

    @app.get("/api/inquiries", dependencies=admin)
    def inquiries():
        with session_scope() as s:
            return [_row(i, "id", "business_id", "email", "message", "reply", "status", "created_at")
                    for i in s.scalars(select(Inquiry).order_by(Inquiry.id.desc()).limit(100))]

    @app.post("/api/leads/import", dependencies=admin)
    def import_leads(body: LeadsIn):
        """Owner-supplied prospects. Contacting them is cold outreach and always needs approval."""
        with session_scope() as s:
            s.get(Business, body.business_id) or _404()
            n = 0
            for e in {x.strip().lower() for x in body.emails if "@" in x}:
                if not s.scalar(select(Lead).where(Lead.business_id == body.business_id, Lead.email == e)):
                    s.add(Lead(business_id=body.business_id, email=e, source="owner_import", consent=False))
                    n += 1
            audit(s, "owner", "import_leads", count=n, business_id=body.business_id)
            return {"imported": n}

    # ------------------------------------------------------------ policy & kill switch
    @app.get("/api/policy", dependencies=admin)
    def get_pol():
        with session_scope() as s:
            p = get_policy(s)
            return {c.key: getattr(p, c.key) for c in p.__mapper__.column_attrs}

    @app.put("/api/policy", dependencies=admin)
    def put_pol(body: PolicyIn):
        with session_scope() as s:
            p = get_policy(s)
            changes = body.model_dump(exclude_none=True)
            cap = config.settings.hard_daily_spend_cap
            if cap is not None and changes.get("global_daily_spend_limit", 0) > cap:
                raise HTTPException(400, f"the server's HARD_DAILY_SPEND_CAP is ${cap:.2f}; "
                                         "change it in the server's environment settings to go higher")
            for k, v in changes.items():
                setattr(p, k, v)
            if abs(p.reinvest_pct + p.operating_pct + p.owner_pct - 100) > 0.01:
                raise HTTPException(400, "reinvest + operating + owner percentages must total 100")
            audit(s, "owner", "update_policy", **changes)
            return {c.key: getattr(p, c.key) for c in p.__mapper__.column_attrs}

    @app.post("/api/kill-switch", dependencies=admin)
    def kill(body: KillIn):
        with session_scope() as s:
            stt = get_state(s)
            stt.kill_switch, stt.kill_reason = body.active, body.reason or None
            if body.active:
                for t in s.scalars(select(Task).where(Task.status == "pending")):
                    t.status = "cancelled"
            audit(s, "owner", "kill_switch", active=body.active, reason=body.reason)
            notify(s, f"Kill switch {'ACTIVATED' if body.active else 'released'}: {body.reason}", "error")
            return {"kill_switch": stt.kill_switch}

    @app.post("/api/worker/tick", dependencies=admin)
    def manual_tick():
        from app.worker import tick

        return tick()

    @app.post("/api/dev/simulate-sale/{business_id}", dependencies=admin)
    def simulate_sale(business_id: int):
        if config.settings.is_production:
            raise HTTPException(403, "simulation is disabled in production mode")
        with session_scope() as s:
            b = s.get(Business, business_id) or _404()
            n = s.scalar(select(func.count(Transaction.id)).where(Transaction.business_id == b.id))
            tx = record(s, agent_id=b.agent_id, business_id=b.id, kind="revenue", category="sale",
                        amount=b.price_usd, source="simulation", external_id=f"sim-{b.id}-{n}-{now().timestamp()}",
                        description="SIMULATED sale (development mode)", simulated=True)
            activity(s, b.agent_id, "money", f"Sale: ${b.price_usd:.2f} for {b.name}",
                     business_id=b.id, amount=b.price_usd, simulated=True)
            return {"id": tx.id, "simulated": True}

    # ------------------------------------------------------------ public business sites
    def _biz(s, slug: str) -> Business:
        b = s.scalar(select(Business).where(Business.slug == slug))
        if not b or b.status in ("paused", "closed"):
            raise HTTPException(404)
        return b

    @app.get("/s/{slug}/", response_class=HTMLResponse)
    def site(slug: str):
        with session_scope() as s:
            b = _biz(s, slug)
            b.page_views += 1
        return FileResponse(_safe_path(slug, "index.html"))

    @app.get("/s/{slug}/buy")
    def buy(slug: str):
        with session_scope() as s:
            b = _biz(s, slug)
            if not b.payment_link_url:
                return RedirectResponse(f"/s/{slug}/", 303)
            b.checkout_clicks += 1
            return RedirectResponse(b.payment_link_url, 303)

    @app.get("/s/{slug}/thanks", response_class=HTMLResponse)
    def thanks(slug: str, session_id: str):
        with session_scope() as s:
            b = _biz(s, slug)
            try:
                sess = stripe_client.retrieve_session(session_id)
            except Exception:  # noqa: BLE001
                raise HTTPException(400, "could not verify payment")
            if sess.get("payment_status") != "paid" or sess.get("payment_link") != b.payment_link_id:
                raise HTTPException(402, "payment not completed")
            stripe_client.record_session(s, b, sess)
            return HTMLResponse(sites.render_delivery(b, sites.product_html(b)))

    @app.get("/s/{slug}/sitemap.xml")
    def sitemap(slug: str):
        return FileResponse(_safe_path(slug, "sitemap.xml"), media_type="application/xml")

    @app.get("/s/{slug}/blog/{article}/", response_class=HTMLResponse)
    def article(slug: str, article: str):
        return FileResponse(_safe_path(slug, "blog", article, "index.html"))

    @app.post("/api/public/{slug}/inquiry", response_class=HTMLResponse)
    def inquiry(slug: str, email: str = Form(...), message: str = Form(...)):
        with session_scope() as s:
            b = _biz(s, slug)
            s.add(Inquiry(business_id=b.id, email=email[:200], message=message[:5000]))
            back = b.site_url or f"/s/{slug}/"
        return HTMLResponse(f"<p>Thanks — we'll reply by email shortly.</p><a href='{html_escape(back)}'>Back</a>")

    @app.get("/api/public/{slug}/pv")
    def page_view(slug: str):
        """1x1 view counter for sites hosted elsewhere (e.g. Cloudflare Pages)."""
        with session_scope() as s:
            b = s.scalar(select(Business).where(Business.slug == slug))
            if b:
                b.page_views += 1
        return Response(PIXEL, media_type="image/gif", headers={"Cache-Control": "no-store"})

    @app.post("/api/public/{slug}/subscribe", response_class=HTMLResponse)
    def subscribe(slug: str, email: str = Form(...), consent: str = Form("")):
        if consent != "yes":
            raise HTTPException(400, "consent required")
        with session_scope() as s:
            b = _biz(s, slug)
            if not s.scalar(select(Lead).where(Lead.business_id == b.id, Lead.email == email.lower())):
                s.add(Lead(business_id=b.id, email=email.lower()[:200], source="inbound_form", consent=True))
            back = b.site_url or f"/s/{slug}/"
        return HTMLResponse(f"<p>Subscribed. You can unsubscribe at any time.</p><a href='{html_escape(back)}'>Back</a>")

    @app.get("/api/public/{slug}/unsubscribe", response_class=PlainTextResponse)
    def unsubscribe(slug: str, e: str):
        with session_scope() as s:
            b = s.scalar(select(Business).where(Business.slug == slug))
            for lead in s.scalars(select(Lead).where(Lead.email == e.lower(),
                                                     Lead.business_id == (b.id if b else -1))):
                lead.unsubscribed = True
        return "You have been unsubscribed."

    # ------------------------------------------------------------ Stripe webhook
    @app.post("/webhooks/stripe")
    async def stripe_webhook(request: Request, stripe_signature: str = Header(default="")):
        secret = config.settings.stripe_webhook_secret
        if not secret:
            raise HTTPException(503, "STRIPE_WEBHOOK_SECRET not configured")
        payload = await request.body()
        if not stripe_client.verify_webhook(payload, stripe_signature, secret):
            raise HTTPException(400, "bad signature")
        event = json.loads(payload)
        if event.get("type") in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
            obj = event["data"]["object"]
            with session_scope() as s:
                b = s.scalar(select(Business).where(Business.payment_link_id == obj.get("payment_link")))
                if b:
                    # Re-fetch from Stripe so the ledger never trusts the webhook body alone.
                    sess = stripe_client.retrieve_session(obj["id"])
                    stripe_client.record_session(s, b, sess)
        elif event.get("type") == "charge.refunded":
            obj = event["data"]["object"]
            with session_scope() as s:
                tx = s.scalar(select(Transaction).where(Transaction.source == "stripe",
                                                        Transaction.description.contains(obj.get("payment_intent") or "~")))
                if tx:
                    record(s, agent_id=tx.agent_id, business_id=tx.business_id, kind="refund", category="refund",
                           amount=(obj.get("amount_refunded") or 0) / 100, source="stripe",
                           external_id=f"refund-{obj['id']}", description="Stripe refund")
        return {"received": True}

    @app.exception_handler(SafetyError)
    async def safety_handler(_req, exc: SafetyError):
        return JSONResponse({"detail": f"{type(exc).__name__}: {exc}"}, status_code=409)


def _safe_path(*parts: str) -> str:
    base = os.path.realpath(config.settings.sites_dir)
    p = os.path.realpath(os.path.join(base, *parts))
    if not p.startswith(base + os.sep) or not os.path.isfile(p):
        raise HTTPException(404)
    return p


def _404():
    raise HTTPException(404, "not found")

