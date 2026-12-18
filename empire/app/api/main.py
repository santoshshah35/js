"""FastAPI app: owner dashboard + controls, public storefront sites, analytics,
payment webhooks, health endpoint.

Public (no auth):  /s/{slug}/...  /t/{business_id}  /go/{business_id}
                   /lead/{business_id}  /webhooks/...  /health
Owner (HTTP Basic, user 'owner'):  everything else.
"""
from __future__ import annotations

import json
import logging
import re
import secrets
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import config, db as dbm, llm, ops
from app.factory import spawner
from app.finance import ledger
from app.launch import eligibility, providers, site
from app.launch.providers import Gumroad, LemonSqueezy, ProviderError
from app.models import (Agent, Approval, Business, ContentPiece, Event, Evidence, Expense, Lead, Listing, Memory,
                        Opportunity, PageView, Product, Sale, Task, utcnow)
from app.orchestrator import Context, TickLock, tick
from app.policy import DEFAULTS, get_policy, set_policy
from app.products.builder import _md_to_html
from app.sales import agent as sales

log = logging.getLogger("empire.api")
app = FastAPI(title="Autonomous Digital Business Network", docs_url="/api/docs")
security = HTTPBasic()
TPL = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=select_autoescape(["html"]))
TPL.filters["money"] = lambda v: f"${(v or 0):,.2f}"
TPL.filters["dt"] = lambda d: d.strftime("%Y-%m-%d %H:%M") if d else "—"
TPL.filters["tojson_pretty"] = lambda v: json.dumps(v, indent=2, default=str)
_ANALYTICS_SALT = secrets.token_hex(16)
_OWNER_PASSWORD = {"value": None}


@app.on_event("startup")
def _startup():
    dbm.create_all()
    pw = config.settings.owner_password
    if not pw:
        pw = secrets.token_urlsafe(12)
        log.warning("OWNER_PASSWORD not set; generated one-time dashboard password: %s", pw)
    _OWNER_PASSWORD["value"] = pw


def owner(request: Request, creds: HTTPBasicCredentials = Depends(security)) -> str:
    expected = _OWNER_PASSWORD["value"] or config.settings.owner_password or ""
    ok = secrets.compare_digest(creds.username, "owner") and bool(expected) and \
        secrets.compare_digest(creds.password, expected)
    if not ok:
        raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Basic"})
    if request.method == "POST":  # CSRF: form posts must come from this origin
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin and urlparse(origin).netloc != request.url.netloc:
            raise HTTPException(403, "cross-origin request refused")
    return creds.username


def render(name: str, **ctx) -> HTMLResponse:
    return HTMLResponse(TPL.get_template(name).render(**ctx))


def back(to: str = "/") -> RedirectResponse:
    return RedirectResponse(to, status_code=303)


# =============================================================== health
@app.get("/health")
def health(db: Session = Depends(dbm.get_db)):
    master = db.query(Agent).filter(Agent.role == "master").first()
    hb = master.last_heartbeat if master else None
    worker_ok = bool(hb and utcnow() - hb < timedelta(seconds=config.settings.worker_interval_seconds * 5 + 120))
    return {"api": "ok", "worker_heartbeat": hb.isoformat() if hb else None, "worker_ok": worker_ok,
            "kill_switch": get_policy(db)["kill_switch"]}


# =============================================================== dashboard
def summary(db: Session) -> dict:
    p = ledger.portfolio(db)
    bizs = db.query(Business).all()
    products = db.query(Product).all()
    ranking = sorted(({"b": b, **p["businesses"][b.id]} for b in bizs), key=lambda r: r["net_profit_usd"], reverse=True)
    return {
        "totals": p["totals"],
        "counts": {
            "businesses": len(bizs),
            "live": sum(1 for b in bizs if b.stage == "live"),
            "agents_active": db.query(Agent).filter(Agent.status == "active").count(),
            "agents_total": db.query(Agent).count(),
            "products": len(products),
            "products_published": sum(1 for x in products if x.status == "published"),
            "products_failed": sum(1 for x in products if x.status == "qa_failed"),
            "successful_businesses": sum(1 for r in ranking if r["sales_count"] > 0 and r["net_profit_usd"] > 0),
            "failed_businesses": sum(1 for b in bizs if b.stage in ("failed", "paused")),
            "pending_approvals": db.query(Approval).filter(Approval.status == "pending").count()
            + db.query(ContentPiece).filter(ContentPiece.status == "needs_approval").count(),
            "opportunities": db.query(Opportunity).count(),
            "evidence": db.query(Evidence).count(),
            "spawns": db.query(Event).filter(Event.type == "factory.spawn").count(),
        },
        "ranking": ranking,
        "daily_revenue": ledger.daily_revenue(db, 30),
        "api_24h": llm.api_spend_since(db, utcnow() - timedelta(days=1)),
        "tasks": db.query(Task).filter(Task.status.in_(("pending", "running"))).order_by(Task.run_after).limit(20).all(),
        "failed_tasks": db.query(Task).filter(Task.status == "failed").order_by(Task.updated_at.desc()).limit(10).all(),
        "events": db.query(Event).order_by(Event.id.desc()).limit(25).all(),
        "missing": config.settings.missing_credentials(),
        "policy": get_policy(db),
        "health": health(db),
    }


@app.get("/", response_class=HTMLResponse)
def dashboard(db: Session = Depends(dbm.get_db), _=Depends(owner)):
    return render("overview.html", s=summary(db), page="overview")


@app.get("/api/summary")
def api_summary(db: Session = Depends(dbm.get_db), _=Depends(owner)):
    s = summary(db)
    return JSONResponse(json.loads(json.dumps({
        "totals": s["totals"], "counts": s["counts"], "api_24h": s["api_24h"], "health": s["health"],
        "ranking": [{"id": r["b"].id, "name": r["b"].name, "stage": r["b"].stage,
                     "net_profit_usd": r["net_profit_usd"], "sales": r["sales_count"]} for r in s["ranking"]],
        "missing_credentials": s["missing"]}, default=str)))


@app.get("/businesses/{bid}", response_class=HTMLResponse)
def business_page(bid: str, db: Session = Depends(dbm.get_db), _=Depends(owner)):
    b = db.get(Business, bid) or _404()
    return render("business.html", page="businesses", b=b, alloc=ledger.allocation(db, bid),
                  funnel=sales.funnel(db, bid), opp=db.get(Opportunity, b.opportunity_id) if b.opportunity_id else None,
                  products=db.query(Product).filter(Product.business_id == bid).order_by(Product.version.desc()).all(),
                  listings=db.query(Listing).filter(Listing.business_id == bid).all(),
                  sales=db.query(Sale).filter(Sale.business_id == bid).order_by(Sale.occurred_at.desc()).limit(50).all(),
                  expenses=db.query(Expense).filter(Expense.business_id == bid).order_by(Expense.created_at.desc()).limit(50).all(),
                  content=db.query(ContentPiece).filter(ContentPiece.business_id == bid).order_by(ContentPiece.created_at.desc()).all(),
                  agents=db.query(Agent).filter((Agent.business_id == bid) | (Agent.id == b.agent_id)).all(),
                  events=db.query(Event).filter(Event.business_id == bid).order_by(Event.id.desc()).limit(40).all(),
                  expansion=spawner.expansion_check(db, b), diagnosis=sales.diagnose(db, b),
                  tasks=db.query(Task).filter(Task.business_id == bid).order_by(Task.updated_at.desc()).limit(20).all())


@app.get("/agents", response_class=HTMLResponse)
def agents_page(db: Session = Depends(dbm.get_db), _=Depends(owner)):
    agents = db.query(Agent).order_by(Agent.generation, Agent.created_at).all()
    spent = {a.id: llm.spent_by_agent(db, a.id) for a in agents}
    tree: dict = {}
    for a in agents:
        tree.setdefault(a.parent_id, []).append(a)
    return render("agents.html", page="agents", agents=agents, tree=tree, spent=spent,
                  memories=db.query(Memory).order_by(Memory.created_at.desc()).limit(60).all())


@app.get("/research", response_class=HTMLResponse)
def research_page(db: Session = Depends(dbm.get_db), _=Depends(owner)):
    opps = db.query(Opportunity).order_by(Opportunity.created_at.desc()).limit(100).all()
    ev_ids = {i for o in opps for i in o.evidence_ids}
    evidence = {e.id: e for e in db.query(Evidence).filter(Evidence.id.in_(ev_ids)).all()} if ev_ids else {}
    return render("research.html", page="research", opps=opps, evidence=evidence)


@app.get("/approvals", response_class=HTMLResponse)
def approvals_page(db: Session = Depends(dbm.get_db), _=Depends(owner)):
    return render("approvals.html", page="approvals",
                  approvals=db.query(Approval).order_by(Approval.created_at.desc()).limit(50).all(),
                  drafts=db.query(ContentPiece).filter(ContentPiece.status == "needs_approval").all(),
                  products={p.business_id: p for p in db.query(Product).all()})


@app.get("/settings", response_class=HTMLResponse)
def settings_page(db: Session = Depends(dbm.get_db), _=Depends(owner)):
    s = config.settings
    return render("settings.html", page="settings", policy=get_policy(db), defaults=DEFAULTS,
                  missing=s.missing_credentials(), eligibility=eligibility.for_country(s.owner_country),
                  country=s.owner_country, hard={"max_agents": s.hard_max_agents, "max_generation": s.hard_max_generation,
                                                 "daily_api_usd": s.hard_daily_api_usd,
                                                 "max_child_budget_usd": s.hard_max_child_budget_usd})


@app.get("/events", response_class=HTMLResponse)
def events_page(db: Session = Depends(dbm.get_db), _=Depends(owner)):
    return render("events.html", page="events", events=db.query(Event).order_by(Event.id.desc()).limit(300).all())


@app.get("/download/product/{pid}")
def download_product(pid: str, db: Session = Depends(dbm.get_db), _=Depends(owner)):
    p = db.get(Product, pid) or _404()
    name = Path(p.bundle_path or f"{p.id}.zip").name
    if p.bundle_data:
        return Response(p.bundle_data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})
    if not p.bundle_path or not Path(p.bundle_path).exists():
        _404()
    return FileResponse(p.bundle_path, filename=name)


# =============================================================== owner actions
@app.post("/actions/agent/{aid}/{action}")
def agent_action(aid: str, action: str, db: Session = Depends(dbm.get_db), _=Depends(owner)):
    a = db.get(Agent, aid) or _404()
    if a.role == "master":
        raise HTTPException(400, "use the kill switch to stop the master agent")
    targets = [a] + (db.query(Agent).filter(Agent.parent_id == a.id, Agent.role.in_(spawner.ROLES)).all()
                     if a.role == "business" else [])
    biz = db.get(Business, a.business_id) if a.business_id else None
    if action == "pause":
        for t in targets:
            t.status = "paused"
        if biz and a.role == "business" and biz.stage not in ("failed", "terminated"):
            biz.paused_reason = "paused by owner"
            biz.site = {**(biz.site or {}), "resume_stage": biz.stage}
            biz.stage = "paused"
    elif action == "resume":
        for t in targets:
            t.status = "active"
        if biz and a.role == "business" and biz.stage == "paused":
            biz.stage = (biz.site or {}).get("resume_stage") or ("live" if biz.launched_at else "researching")
            biz.paused_reason = None
            db.query(Task).filter(Task.business_id == biz.id, Task.status == "failed").update({"status": "done"})
    elif action == "terminate":
        for t in targets:
            t.status = "terminated"
        if biz and a.role == "business":
            biz.stage = "terminated"
    else:
        raise HTTPException(400, "unknown action")
    ops.record(db, f"owner.agent_{action}", f"Owner {action}d {a.name}", agent_id=a.id, business_id=a.business_id)
    return back(f"/businesses/{a.business_id}" if a.business_id else "/agents")


@app.post("/actions/business/{bid}/budget")
def business_budget(bid: str, budget_usd: float = Form(...), db: Session = Depends(dbm.get_db), _=Depends(owner)):
    b = db.get(Business, bid) or _404()
    cap = config.settings.hard_max_child_budget_usd * 4
    if not 0 <= budget_usd <= cap:
        raise HTTPException(400, f"budget must be between 0 and {cap}")
    b.budget_limit_usd = budget_usd
    agent = db.get(Agent, b.agent_id)
    agent.budget_limit_usd = budget_usd
    ops.record(db, "owner.budget", f"Budget for {b.name} set to ${budget_usd:.2f}", business_id=bid)
    return back(f"/businesses/{bid}")


@app.post("/actions/policy")
async def update_policy(request: Request, db: Session = Depends(dbm.get_db), _=Depends(owner)):
    form = await request.form()
    updates = {}
    for key, default in DEFAULTS.items():
        if isinstance(default, bool):
            updates[key] = form.get(key) == "on"
        elif key in form:
            updates[key] = form.get(key)
    try:
        set_policy(db, updates)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    ops.record(db, "owner.policy", "Owner updated policy", data={k: str(v) for k, v in updates.items()})
    return back("/settings")


@app.post("/actions/kill_switch/{state}")
def kill_switch(state: str, db: Session = Depends(dbm.get_db), _=Depends(owner)):
    set_policy(db, {"kill_switch": state == "on"})
    ops.record(db, "owner.kill_switch", f"Kill switch {state}", level="warn", notify=True)
    return back("/")


@app.post("/actions/start_first_business")
def start_first(db: Session = Depends(dbm.get_db), _=Depends(owner)):
    policy = get_policy(db)
    master = spawner.get_master(db)
    try:
        spawner.spawn_business(db, master, budget_usd=policy["seed_budget_usd"], funded_from="owner_seed")
    except PermissionError as exc:
        raise HTTPException(400, str(exc))
    return back("/")


@app.post("/actions/tick")
def run_tick(db: Session = Depends(dbm.get_db), _=Depends(owner)):
    with TickLock() as acquired:
        if not acquired:
            raise HTTPException(409, "worker is mid-tick; try again shortly")
        tick(db, Context())
    return back("/")


@app.post("/actions/approval/{apid}")
def decide_approval(apid: str, decision: str = Form(...), provider: str = Form(""), product_id: str = Form(""),
                    checkout_url: str = Form(""), reason: str = Form(""), db: Session = Depends(dbm.get_db),
                    _=Depends(owner)):
    a = db.get(Approval, apid) or _404()
    if a.status != "pending":
        raise HTTPException(400, "already decided")
    a.status = "approved" if decision == "approve" else "rejected"
    a.response = {"provider": provider.strip().lower(), "product_id": product_id.strip(),
                  "checkout_url": checkout_url.strip(), "reason": reason}
    a.decided_at = utcnow()
    ops.record(db, "owner.approval", f"{a.status}: {a.title}", business_id=a.business_id)
    return back("/approvals")


@app.post("/actions/content/{cid}/{decision}")
def decide_content(cid: str, decision: str, db: Session = Depends(dbm.get_db), _=Depends(owner)):
    c = db.get(ContentPiece, cid) or _404()
    # Approving marks the draft as cleared for the owner to post from their own account.
    c.status = "approved_for_owner_posting" if decision == "approve" else "rejected"
    return back("/approvals")


@app.post("/actions/expense")
def add_expense(business_id: str = Form(""), category: str = Form(...), amount_usd: float = Form(...),
                description: str = Form(""), db: Session = Depends(dbm.get_db), _=Depends(owner)):
    if category not in ("hosting", "marketing", "domain", "tools", "other") or amount_usd <= 0:
        raise HTTPException(400, "invalid expense")
    db.add(Expense(business_id=business_id or None, category=category, amount_usd=amount_usd,
                   description=description, source="owner_manual"))
    return back(f"/businesses/{business_id}" if business_id else "/")


# =============================================================== public storefront
def _site_business(db: Session, slug: str) -> Business:
    b = db.query(Business).filter(Business.slug == slug).first()
    if not b or not b.site or b.stage in ("terminated",):
        _404()
    return b


def _variant(request: Request, b: Business) -> str:
    if b.site.get("winner"):
        return b.site["winner"]
    v = request.cookies.get(f"v_{b.id}")
    return v if v in ("a", "b") else secrets.choice(["a", "b"])


@app.get("/s/{slug}/", response_class=HTMLResponse)
def landing(slug: str, request: Request, db: Session = Depends(dbm.get_db)):
    b = _site_business(db, slug)
    v = _variant(request, b)
    arts = db.query(ContentPiece).filter(ContentPiece.business_id == b.id, ContentPiece.kind == "article",
                                         ContentPiece.status == "published").order_by(ContentPiece.created_at.desc()).limit(10).all()
    resp = HTMLResponse(site.render_landing(b, v, arts))
    resp.set_cookie(f"v_{b.id}", v, max_age=60 * 60 * 24 * 30, samesite="lax")
    return resp


@app.get("/s/{slug}/blog", response_class=HTMLResponse)
def blog(slug: str, db: Session = Depends(dbm.get_db)):
    b = _site_business(db, slug)
    arts = db.query(ContentPiece).filter(ContentPiece.business_id == b.id, ContentPiece.kind == "article",
                                         ContentPiece.status == "published").all()
    return HTMLResponse(site.render_page(b, "blog", articles=arts))


@app.get("/s/{slug}/blog/{aslug}", response_class=HTMLResponse)
def article(slug: str, aslug: str, db: Session = Depends(dbm.get_db)):
    b = _site_business(db, slug)
    a = db.query(ContentPiece).filter(ContentPiece.business_id == b.id, ContentPiece.slug == aslug,
                                      ContentPiece.status == "published").first() or _404()
    return HTMLResponse(site.render_page(b, "article", article=a, body_html=_md_to_html(a.body)))


@app.get("/s/{slug}/sitemap.xml")
def sitemap(slug: str, db: Session = Depends(dbm.get_db)):
    b = _site_business(db, slug)
    base = f"{config.settings.public_base_url}/s/{slug}"
    urls = [f"{base}/", f"{base}/blog"] + [f"{base}/blog/{a.slug}" for a in db.query(ContentPiece).filter(
        ContentPiece.business_id == b.id, ContentPiece.kind == "article", ContentPiece.status == "published")]
    body = "".join(f"<url><loc>{u}</loc></url>" for u in urls)
    return Response(f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>',
                    media_type="application/xml")


@app.get("/s/{slug}/{page}", response_class=HTMLResponse)
def legal(slug: str, page: str, db: Session = Depends(dbm.get_db)):
    titles = {"privacy": "Privacy Policy", "terms": "Terms of Use", "refunds": "Refund Policy"}
    if page not in titles:
        _404()
    return HTMLResponse(site.render_page(_site_business(db, slug), "legal", page=page, title=titles[page]))


def _track(db: Session, request: Request, bid: str, kind: str, path: str, variant=None, referrer=None, utm=None):
    ua = request.headers.get("user-agent", "")
    ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "").split(",")[0].strip()
    db.add(PageView(business_id=bid, kind=kind, path=path[:300], variant=variant if variant in ("a", "b") else None,
                    referrer=(referrer or "")[:500] or None, utm_source=(utm or "")[:100] or None,
                    visitor_hash=sales.visitor_hash(ip, ua, _ANALYTICS_SALT), is_bot=sales.is_bot(ua)))


@app.post("/t/{bid}")
async def track(bid: str, request: Request, db: Session = Depends(dbm.get_db)):
    if not db.get(Business, bid):
        return Response(status_code=204)
    try:
        d = json.loads((await request.body())[:2000] or b"{}")
    except Exception:
        d = {}
    _track(db, request, bid, "view", str(d.get("p", "/")), d.get("v"), d.get("r"), d.get("u"))
    return Response(status_code=204)


@app.get("/go/{bid}")
def go_checkout(bid: str, request: Request, v: str = "", db: Session = Depends(dbm.get_db)):
    b = db.get(Business, bid) or _404()
    url = (b.site or {}).get("checkout_url")
    if not url:
        _404()
    _track(db, request, bid, "checkout_click", "/go", v)
    return RedirectResponse(url, status_code=302)


EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[a-z]{2,}$", re.I)


@app.post("/lead/{bid}", response_class=HTMLResponse)
def lead(bid: str, request: Request, email: str = Form(...), consent: str = Form(""),
         db: Session = Depends(dbm.get_db)):
    b = db.get(Business, bid) or _404()
    if consent != "yes" or not EMAIL_RE.match(email.strip()):
        raise HTTPException(400, "valid email and consent required")
    if not db.query(Lead).filter(Lead.business_id == bid, Lead.email == email.strip().lower()).first():
        db.add(Lead(business_id=bid, email=email.strip().lower(),
                    consent_text=f"Agreed to receive emails from {b.brand.get('brand_name')} about this product"))
        _track(db, request, bid, "lead", "/lead")
    return HTMLResponse(f"<p style='font-family:system-ui;padding:40px'>Thanks — you're subscribed. "
                        f"<a href='/s/{b.slug}/'>Back</a></p>")


# =============================================================== payment webhooks
@app.post("/webhooks/gumroad/{secret}")
async def gumroad_ping(secret: str, request: Request, db: Session = Depends(dbm.get_db)):
    form = dict(await request.form())
    try:
        ps = Gumroad.parse_ping(form, secret)
    except ProviderError as exc:
        ops.record(db, "webhook.rejected", f"gumroad: {exc}", level="warn")
        raise HTTPException(403, "rejected")
    sales.ingest_sale(db, ps, "webhook_secret")
    return {"ok": True}


@app.post("/webhooks/lemonsqueezy")
async def lemonsqueezy_hook(request: Request, db: Session = Depends(dbm.get_db)):
    raw = await request.body()
    if not LemonSqueezy.verify_signature(raw, request.headers.get("x-signature")):
        ops.record(db, "webhook.rejected", "lemonsqueezy: bad signature", level="warn")
        raise HTTPException(403, "bad signature")
    event, ps = LemonSqueezy.parse_webhook(json.loads(raw))
    if ps:
        if event == "order_refunded":
            ps.refunded = True
        sales.ingest_sale(db, ps, "webhook_signature")
    return {"ok": True, "event": event}


def _404():
    raise HTTPException(404, "not found")
