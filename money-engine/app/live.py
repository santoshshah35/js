"""Plain-language, per-agent live view: which AI it uses, what it is doing now, how far
its business has got, what it is earning, and what it did recently."""
from __future__ import annotations

from sqlalchemy import func, select

from app import config
from app.finance import agent_pnl
from app.models import Activity, Agent, ApiUsage, Business, ContentPiece, Task, Transaction, now

TASK_TEXT = {
    "find_opportunities": "Researching business ideas and scoring them",
    "launch_business": "Building the business: plan, product and website",
    "create_content": "Writing an SEO article to bring visitors",
    "run_pipeline": "Following up with interested customers",
    "answer_inquiries": "Answering customer questions",
    "sync_finance": "Checking for new sales and updating the books",
}
STAGES = ["research", "building", "operating", "earning"]


def _why(error: str | None) -> str:
    e = error or ""
    if "busy right now" in e or "high demand" in e or "(503)" in e:
        return "Google's AI is busy right now (high demand); it retries automatically"
    if "rate limit" in e.lower():
        return "the AI's free-tier limit was reached"
    if "ApprovalRequired" in e:
        return "it is waiting for your approval (see Pending approvals)"
    if any(k in e for k in ("API_KEY_INVALID", "API key not valid", "invalid x-api-key", "AuthenticationError")):
        return "the AI key was rejected: check your settings"
    if "daily spend limit" in e or "budget exhausted" in e or "LimitExceeded" in e:
        return "a spending limit was reached: " + e.split(":", 1)[-1].strip()[:120]
    if "KillSwitch" in e:
        return "the emergency stop is on"
    return "of an error: " + " ".join(e.split())[:160]


def _now_state(s, a: Agent) -> dict:
    if a.status != "active":
        return {"state": "stopped", "text": f"{a.status.capitalize()}: {a.status_reason or 'by you'}"}
    tasks = s.scalars(select(Task).where(Task.agent_id == a.id, Task.status.in_(["running", "pending"]))
                      .order_by(Task.id.desc())).all()
    running = next((t for t in tasks if t.status == "running"), None)
    if running:
        return {"state": "working", "text": TASK_TEXT.get(running.kind, running.kind), "since": running.updated_at}
    pending = next((t for t in tasks if t.status == "pending"), None)
    if pending:
        label = TASK_TEXT.get(pending.kind, pending.kind)
        if pending.run_after > now() and pending.last_error:
            return {"state": "waiting", "text": f"{label}: paused because {_why(pending.last_error)}",
                    "until": pending.run_after}
        return {"state": "queued", "text": f"About to start: {label}", "until": pending.run_after}
    return {"state": "idle", "text": "Between jobs: the next check-up starts automatically within a few minutes"}


def live(s) -> list[dict]:
    st = config.settings
    out = []
    day = now().replace(hour=0, minute=0, second=0, microsecond=0)
    agents = s.scalars(select(Agent).order_by(Agent.status != "active", Agent.id)).all()
    for a in agents:
        pnl = agent_pnl(s, a.id)
        usage = s.execute(select(func.count(ApiUsage.id), func.coalesce(func.sum(ApiUsage.cost), 0.0))
                          .where(ApiUsage.agent_id == a.id)).one()
        last_model = s.scalar(select(ApiUsage.model).where(ApiUsage.agent_id == a.id)
                              .order_by(ApiUsage.id.desc()).limit(1))
        sales = s.scalar(select(func.count(Transaction.id)).where(
            Transaction.agent_id == a.id, Transaction.kind == "revenue",
            *([] if not st.is_production else [Transaction.simulated.is_(False)])))
        rev_today = float(s.scalar(select(func.coalesce(func.sum(Transaction.amount), 0.0)).where(
            Transaction.agent_id == a.id, Transaction.kind == "revenue", Transaction.created_at >= day,
            *([] if not st.is_production else [Transaction.simulated.is_(False)]))))
        biz = s.scalar(select(Business).where(Business.agent_id == a.id).order_by(Business.id.desc()).limit(1))
        stage = "earning" if pnl["revenue"] > 0 else a.stage
        acts = s.scalars(select(Activity).where(Activity.agent_id == a.id)
                         .order_by(Activity.id.desc()).limit(8)).all()
        out.append({
            "id": a.id, "uid": a.uid, "name": a.name, "status": a.status, "depth": a.depth,
            "parent_id": a.parent_id, "objective": a.objective,
            "ai": {"provider": st.llm_provider, "model": last_model, "calls": usage[0], "cost": float(usage[1])},
            "now": _now_state(s, a),
            "stage": stage, "stage_index": STAGES.index(stage) if stage in STAGES else 0,
            "business": None if not biz else {
                "name": biz.name, "status": biz.status, "site_url": biz.site_url, "price": biz.price_usd,
                "views": biz.page_views, "checkout_clicks": biz.checkout_clicks, "simulated": biz.simulated,
                "articles": s.scalar(select(func.count(ContentPiece.id)).where(ContentPiece.business_id == biz.id)),
                "taking_payments": bool(biz.payment_link_url)},
            "earnings": {"revenue": pnl["revenue"], "expenses": pnl["expenses"], "ai_cost": float(usage[1]),
                         "profit": pnl["operating_profit"], "budget_left": max(0.0, a.budget - pnl["expenses"]),
                         "budget": a.budget, "sales": sales, "revenue_today": rev_today},
            "activity": [{"text": x.text, "kind": x.kind, "at": x.created_at, "simulated": x.simulated,
                          "amount": x.amount} for x in acts],
            "last_run_at": a.last_run_at,
        })
    return out


def recent_feed(s, limit: int = 30) -> list[dict]:
    rows = s.execute(select(Activity, Agent.name).join(Agent, Agent.id == Activity.agent_id)
                     .order_by(Activity.id.desc()).limit(limit)).all()
    return [{"agent": name, "text": x.text, "kind": x.kind, "at": x.created_at, "simulated": x.simulated,
             "amount": x.amount} for x, name in rows]

