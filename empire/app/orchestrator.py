"""Master agent + business lifecycle state machine.

Each worker tick:
  master: heartbeat -> kill-switch check -> cost accrual -> seed first business
          (if owner enabled it) -> step every active business -> health checks
  business: run the task for its current stage, with retries + exponential
          backoff, budget enforcement and failure analysis written to memory.

Stage flow:
  researching -> building -> qa -> launch_prep -> awaiting_listing -> live
  (live businesses run recurring sales-sync / growth / manager-review tasks;
   the manager review also asks the factory whether to spawn a child.)
"""
from __future__ import annotations

import logging
import threading
import traceback
from datetime import timedelta
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app import config, llm, memory, ops
from app.factory import spawner
from app.finance import ledger
from app.growth import agent as growth
from app.launch import providers, site
from app.models import Agent, Approval, Business, Listing, Opportunity, Product, Sale, Task, utcnow
from app.policy import get_policy
from app.products import builder, qa
from app.research import agent as research
from app.research.sources import Sources
from app.sales import agent as sales

log = logging.getLogger("empire.orchestrator")
CHECKOUT_HOSTS = ("gumroad.com", "lemonsqueezy.com")
RECURRING = {"live:sync_sales": timedelta(hours=1), "live:growth": timedelta(days=1),
             "live:review": timedelta(days=1)}


class Blocked(RuntimeError):
    """Stage cannot proceed until something external happens (not a failure)."""

    def __init__(self, msg: str, retry_in: timedelta = timedelta(hours=1)):
        super().__init__(msg)
        self.retry_in = retry_in


class Context:
    """Injectable external dependencies (tests swap these for mocks)."""

    def __init__(self, sources: Sources | None = None, http_client=None):
        self.sources = sources
        self.http_client = http_client

    def get_sources(self) -> Sources:
        if self.sources is None:
            self.sources = Sources()
        return self.sources


def role_agent(db: Session, business: Business, role: str) -> Agent:
    return db.query(Agent).filter(Agent.business_id == business.id, Agent.role == role).first() \
        or db.get(Agent, business.agent_id)


def latest_product(db: Session, business: Business) -> Product | None:
    return db.query(Product).filter(Product.business_id == business.id).order_by(Product.version.desc()).first()


# ---------------------------------------------------------------- stage handlers
def stage_researching(db, biz: Business, ctx: Context):
    agent = db.get(Agent, biz.agent_id)
    builder.ensure_workspace(agent)
    rounds = db.query(Task).filter(Task.business_id == biz.id, Task.kind == "stage:researching",
                                   Task.status.in_(("done", "failed"))).count()
    opp = research.run(db, agent, biz, ctx.get_sources())
    if opp:
        biz.stage = "building"
    elif rounds + 1 >= agent.config.get("workflow", {}).get("max_research_rounds", 3):
        _fail(db, biz, "no opportunity met the score threshold after max research rounds")
    else:
        raise Blocked("no opportunity above threshold yet; will research again", timedelta(hours=12))


def stage_building(db, biz: Business, ctx: Context):
    agent = role_agent(db, biz, "product")
    builder.ensure_workspace(agent)
    opp = db.get(Opportunity, biz.opportunity_id)
    prev = latest_product(db, biz)
    feedback = (prev.qa_report or {}).get("feedback", "") if prev and prev.status == "qa_failed" else ""
    builder.build(db, agent, biz, opp, feedback)
    biz.stage = "qa"


def stage_qa(db, biz: Business, ctx: Context):
    agent = role_agent(db, biz, "product")
    opp = db.get(Opportunity, biz.opportunity_id)
    product = latest_product(db, biz)
    report = qa.run(db, agent, biz, opp, product)
    if report["passed"]:
        memory.remember(db, biz.agent_id, "lesson", f"QA passed for {product.kind}",
                        f"v{product.version} passed; review={report['review']}", outcome="worked", business_id=biz.id)
        biz.stage = "launch_prep"
        return
    memory.remember(db, biz.agent_id, "failure", f"QA failed for {product.kind} v{product.version}",
                    report["feedback"][:1500], outcome="failed", business_id=biz.id)
    max_attempts = db.get(Agent, biz.agent_id).config.get("workflow", {}).get("max_build_attempts", 3)
    if product.version >= max_attempts:
        _fail(db, biz, f"product failed QA {product.version} times; not publishing low-quality work")
    else:
        biz.stage = "building"


def stage_launch_prep(db, biz: Business, ctx: Context):
    agent = role_agent(db, biz, "sales")
    opp = db.get(Opportunity, biz.opportunity_id)
    product = latest_product(db, biz)
    builder.restore_files(product)
    site.prepare(db, agent, biz, opp, product)
    biz.stage = "awaiting_listing"


def stage_awaiting_listing(db, biz: Business, ctx: Context):
    apr = db.query(Approval).filter(Approval.business_id == biz.id, Approval.kind == "create_listing") \
        .order_by(Approval.created_at.desc()).first()
    if apr is None:
        biz.stage = "launch_prep"
        return
    if apr.status == "pending":
        raise Blocked("waiting for owner to create the storefront listing", timedelta(minutes=30))
    if apr.status == "rejected":
        pause(db, biz, f"owner rejected listing: {apr.response.get('reason', '')}")
        return
    r = apr.response or {}
    provider, pid, url = r.get("provider"), str(r.get("product_id", "")).strip(), str(r.get("checkout_url", "")).strip()
    host = urlparse(url).netloc.lower()
    if provider not in providers.PROVIDERS_INTEGRATED or not pid or urlparse(url).scheme != "https" \
            or not any(host == h or host.endswith("." + h) for h in CHECKOUT_HOSTS):
        apr.status = "pending"
        apr.details = {**apr.details, "error": "Need provider (gumroad|lemonsqueezy), product_id and an https "
                                              "checkout URL on gumroad.com or lemonsqueezy.com"}
        raise Blocked("listing response invalid; returned to owner", timedelta(minutes=30))
    product = latest_product(db, biz)
    listing = Listing(business_id=biz.id, provider=provider, external_product_id=pid, checkout_url=url,
                      price_cents=int(round(biz.site["price_usd"] * 100)))
    adapter = providers.get(provider, ctx.http_client)
    if adapter.configured():
        info = adapter.verify_product(pid)  # raises on failure -> retried
        listing.verification = info
        listing.status = "verified" if info.get("published") else "unverified"
        if info.get("price_cents") is not None:
            listing.price_cents = int(info["price_cents"])
    else:
        listing.verification = {"note": f"{provider} API key missing; listing not verified, sales sync disabled"}
        ops.record(db, "launch.unverified", listing.verification["note"], level="warn", business_id=biz.id)
    db.add(listing)
    biz.site = {**biz.site, "checkout_url": url, "price_usd": listing.price_cents / 100}
    product.status = "published"
    apr.status = "consumed"
    biz.stage = "live"
    biz.launched_at = utcnow()
    for kind in RECURRING:
        db.add(Task(agent_id=biz.agent_id, business_id=biz.id, kind=kind, run_after=utcnow()))
    ops.record(db, "launch.live", f"{biz.name} is LIVE at {config.settings.site_url(biz.slug)} "
               f"(checkout: {url}, listing {listing.status})", business_id=biz.id, notify=True)


STAGES = {"researching": stage_researching, "building": stage_building, "qa": stage_qa,
          "launch_prep": stage_launch_prep, "awaiting_listing": stage_awaiting_listing}


# ---------------------------------------------------------------- live recurring work
def live_sync_sales(db, biz, ctx):
    return {"new_sales": sales.sync_sales(db, biz, ctx.http_client)}


def live_growth(db, biz, ctx):
    agent = role_agent(db, biz, "growth")
    return growth.run(db, agent, biz, db.get(Opportunity, biz.opportunity_id), latest_product(db, biz),
                      ctx.get_sources())


def live_review(db, biz, ctx):
    """Business-manager agent: P&L, experiment evaluation, pause rules, expansion."""
    policy = get_policy(db)
    manager = role_agent(db, biz, "manager")
    alloc = ledger.allocation(db, biz.id, policy)
    issues = sales.diagnose(db, biz)
    sales.evaluate_experiment(db, role_agent(db, biz, "sales"), biz)
    days_live = (utcnow() - biz.launched_at).days if biz.launched_at else 0
    real_sales = alloc["sales_count"]
    if days_live >= policy["pause_after_days_without_sale"] and real_sales == 0:
        pause(db, biz, f"no sales after {days_live} days live")
        return {"paused": True}
    if days_live >= 14 and alloc["net_profit_usd"] < -policy["pause_if_net_loss_exceeds_usd"]:
        pause(db, biz, f"net loss ${-alloc['net_profit_usd']:.2f} exceeds limit")
        return {"paused": True}
    if real_sales:
        memory.remember(db, manager.id, "fact", "weekly P&L", str(alloc), business_id=biz.id, weight=0.5)
    child = spawner.maybe_expand(db, biz)
    ok, reasons, _ = spawner.expansion_check(db, biz) if child is None else (True, [], {})
    return {"issues": issues, "pnl": alloc, "spawned": child.id if child else None,
            "expansion_blockers": reasons}


LIVE = {"live:sync_sales": live_sync_sales, "live:growth": live_growth, "live:review": live_review}


# ---------------------------------------------------------------- helpers
def pause(db: Session, biz: Business, reason: str) -> None:
    biz.stage = "paused"
    biz.paused_reason = reason
    agent = db.get(Agent, biz.agent_id)
    if agent:
        agent.status = "paused"
    memory.remember(db, biz.agent_id, "failure", "business paused", reason, outcome="failed", business_id=biz.id,
                    weight=1.5)
    master = spawner.get_master(db)
    memory.remember(db, master.id, "lesson", f"paused {biz.name}", reason, outcome="failed", business_id=biz.id)
    ops.record(db, "business.paused", f"{biz.name}: {reason}", business_id=biz.id, level="warn", notify=True)


def _fail(db: Session, biz: Business, reason: str) -> None:
    biz.stage = "failed"
    biz.paused_reason = reason
    master = spawner.get_master(db)
    memory.remember(db, master.id, "failure", f"business {biz.id} failed", reason, outcome="failed", business_id=biz.id)
    ops.record(db, "business.failed", f"{biz.name}: {reason}", business_id=biz.id, level="warn", notify=True)


def _run_task(db: Session, biz: Business, task: Task, fn, ctx: Context) -> None:
    agent = db.get(Agent, biz.agent_id)
    task.status, task.attempts = "running", task.attempts + 1
    db.flush()
    try:
        with db.begin_nested():
            result = fn(db, biz, ctx)
        task.status, task.result, task.error = "done", result or {}, None
        agent.last_error = None
    except Blocked as b:
        task.status, task.attempts, task.error = "pending", task.attempts - 1, str(b)
        task.run_after = utcnow() + b.retry_in
    except llm.LLMUnavailable as exc:
        task.status, task.attempts, task.error = "pending", task.attempts - 1, str(exc)
        task.run_after = utcnow() + timedelta(hours=1)
        agent.last_error = str(exc)
    except llm.BudgetExceeded as exc:
        task.status, task.error = "failed", str(exc)
        if "daily API cap" in str(exc):
            task.status, task.attempts = "pending", task.attempts - 1
            task.run_after = utcnow() + timedelta(hours=2)
        else:
            pause(db, biz, f"budget exhausted: {exc}")
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        agent.last_error = err[:2000]
        task.error = traceback.format_exc()[-4000:]
        if task.attempts >= task.max_attempts:
            task.status = "failed"
            ops.record(db, "task.failed", f"{task.kind} failed permanently: {err[:300]}", business_id=biz.id,
                       agent_id=agent.id, level="error")
            memory.remember(db, agent.id, "failure", f"{task.kind} crashed", err[:1000], outcome="failed",
                            business_id=biz.id)
            if task.kind.startswith("stage:"):
                pause(db, biz, f"{task.kind} failed {task.attempts}x: {err[:200]}")
        else:
            task.status = "pending"
            task.run_after = utcnow() + timedelta(minutes=5 * 2 ** task.attempts)
            ops.record(db, "task.retry", f"{task.kind} attempt {task.attempts} failed: {err[:300]}",
                       business_id=biz.id, agent_id=agent.id, level="warn")
    finally:
        agent.last_heartbeat = utcnow()
        task.updated_at = utcnow()


def step_business(db: Session, biz: Business, ctx: Context) -> None:
    now = utcnow()
    if biz.stage in STAGES:
        kind = f"stage:{biz.stage}"
        task = db.query(Task).filter(Task.business_id == biz.id, Task.kind == kind,
                                     Task.status == "pending").first()
        if task is None:
            task = Task(agent_id=biz.agent_id, business_id=biz.id, kind=kind, run_after=now)
            db.add(task)
            db.flush()
        if task.run_after <= now:
            _run_task(db, biz, task, STAGES[biz.stage], ctx)
    elif biz.stage == "live":
        for kind, fn in LIVE.items():
            task = db.query(Task).filter(Task.business_id == biz.id, Task.kind == kind,
                                         Task.status == "pending").order_by(Task.run_after).first()
            if task is None:
                task = Task(agent_id=biz.agent_id, business_id=biz.id, kind=kind, run_after=now)
                db.add(task)
                db.flush()
            if task.run_after > now:
                continue
            _run_task(db, biz, task, fn, ctx)
            if task.status in ("done", "failed") and biz.stage == "live":
                db.add(Task(agent_id=biz.agent_id, business_id=biz.id, kind=kind, run_after=now + RECURRING[kind]))
            if biz.stage != "live":
                break


def tick(db: Session, ctx: Context | None = None) -> dict:
    ctx = ctx or Context()
    policy = get_policy(db)
    master = spawner.get_master(db)
    master.last_heartbeat = utcnow()
    if policy["kill_switch"]:
        return {"status": "kill_switch"}
    ledger.accrue_hosting(db)
    if spawner.business_agent_count(db) == 0 and policy["auto_start_first_business"]:
        spawner.spawn_business(db, master, budget_usd=policy["seed_budget_usd"], funded_from="owner_seed")
    stepped = 0
    active = db.query(Business).join(Agent, Agent.id == Business.agent_id).filter(
        Agent.status == "active", Business.stage.notin_(("paused", "failed", "terminated"))).all()
    for biz in active:
        step_business(db, biz, ctx)
        db.commit()
        stepped += 1
    stale = db.query(Agent).filter(Agent.role == "business", Agent.status == "active",
                                   Agent.last_heartbeat < utcnow() - timedelta(hours=6)).count()
    return {"status": "ok", "stepped": stepped, "stale_agents": stale}


# ---------------------------------------------------------------- single-runner lock
_local_lock = threading.Lock()


class TickLock:
    """Ensures only one worker ticks at a time (Redis if configured, else in-process)."""

    def __init__(self):
        self.redis = None
        if config.settings.redis_url:
            try:
                import redis
                self.redis = redis.Redis.from_url(config.settings.redis_url)
            except Exception as exc:  # pragma: no cover
                log.warning("redis unavailable, using local lock: %s", exc)

    def __enter__(self):
        if self.redis is not None:
            self.ok = bool(self.redis.set("empire:tick", "1", nx=True, ex=900))
        else:
            self.ok = _local_lock.acquire(blocking=False)
        return self.ok

    def __exit__(self, *exc):
        if self.ok:
            if self.redis is not None:
                self.redis.delete("empire:tick")
            else:
                _local_lock.release()
