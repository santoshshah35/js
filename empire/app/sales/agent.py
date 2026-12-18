"""Sales agent: sale ingestion, sales sync, funnel analytics, A/B testing.

Revenue enters the system only through ``ingest_sale`` from a verified
source. Test-mode orders are stored (for checking the pipeline) but never
count toward revenue or profit.
"""
from __future__ import annotations

import hashlib
import math
from datetime import timedelta

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import memory, ops
from app.launch.providers import ProviderSale, get as get_provider
from app.models import Agent, Business, Listing, PageView, Sale, utcnow

BOT_UA = ("bot", "crawl", "spider", "slurp", "preview", "monitor", "curl", "python", "headless")


def visitor_hash(ip: str, ua: str, salt: str) -> str:
    day = utcnow().strftime("%Y-%m-%d")  # rotates daily; no persistent identifier
    return hashlib.sha256(f"{salt}|{day}|{ip}|{ua}".encode()).hexdigest()[:32]


def is_bot(ua: str) -> bool:
    ua = (ua or "").lower()
    return not ua or any(b in ua for b in BOT_UA)


def business_for_product(db: Session, provider: str, product_id: str) -> Business | None:
    lst = db.query(Listing).filter(Listing.provider == provider, Listing.external_product_id == str(product_id)).first()
    return db.get(Business, lst.business_id) if lst else None


def ingest_sale(db: Session, ps: ProviderSale, verified_via: str) -> Sale | None:
    biz = business_for_product(db, ps.provider, ps.product_id)
    if biz is None:
        ops.record(db, "sales.unmatched", f"{ps.provider} sale {ps.external_id} for unknown product {ps.product_id}",
                   level="warn")
        return None
    existing = db.query(Sale).filter(Sale.provider == ps.provider, Sale.external_id == ps.external_id).first()
    if existing:
        if ps.refunded and not existing.refunded:
            existing.refunded = True
            ops.record(db, "sales.refund", f"Refund on {ps.external_id}", business_id=biz.id)
        return existing
    sale = Sale(business_id=biz.id, provider=ps.provider, external_id=ps.external_id,
                amount_cents=ps.amount_cents, fee_cents=ps.fee_cents, fee_is_estimate=ps.fee_is_estimate,
                currency=ps.currency, refunded=ps.refunded, is_test=ps.is_test, verified_via=verified_via,
                customer_hash=hashlib.sha256(ps.email.lower().encode()).hexdigest() if ps.email else None,
                occurred_at=ps.occurred_at or utcnow(), raw=ps.raw)
    try:
        with db.begin_nested():
            db.add(sale)
    except IntegrityError:
        return db.query(Sale).filter(Sale.provider == ps.provider, Sale.external_id == ps.external_id).first()
    label = "TEST sale (excluded from revenue)" if ps.is_test else "SALE"
    ops.record(db, "sales.new", f"{label}: ${ps.amount_cents / 100:.2f} via {ps.provider} ({verified_via})",
               business_id=biz.id, notify=not ps.is_test)
    return sale


def sync_sales(db: Session, business: Business, client=None) -> int:
    n = 0
    for lst in db.query(Listing).filter(Listing.business_id == business.id, Listing.status == "verified").all():
        provider = get_provider(lst.provider, client)
        if not provider.configured():
            continue
        for ps in provider.list_sales(lst.external_product_id):
            before = db.query(Sale).filter(Sale.provider == ps.provider, Sale.external_id == ps.external_id).count()
            ingest_sale(db, ps, "api_sync")
            n += 0 if before else 1
    return n


def funnel(db: Session, business_id: str, days: int = 30) -> dict:
    since = utcnow() - timedelta(days=days)
    def count(kind, variant=None):
        q = db.query(func.count(func.distinct(PageView.visitor_hash))).filter(
            PageView.business_id == business_id, PageView.kind == kind, PageView.is_bot.is_(False),
            PageView.created_at >= since)
        if variant:
            q = q.filter(PageView.variant == variant)
        return int(q.scalar() or 0)
    sales = db.query(func.count(Sale.id)).filter(Sale.business_id == business_id, Sale.is_test.is_(False),
                                                 Sale.refunded.is_(False), Sale.occurred_at >= since).scalar() or 0
    views, clicks = count("view"), count("checkout_click")
    out = {"days": days, "visitors": views, "checkout_clicks": clicks, "sales": int(sales), "leads": count("lead"),
           "click_rate": clicks / views if views else 0.0, "sale_rate": sales / views if views else 0.0,
           "variants": {v: {"visitors": count("view", v), "clicks": count("checkout_click", v)} for v in ("a", "b")}}
    return out


def _z_test(c1, n1, c2, n2) -> float:
    if min(n1, n2) == 0:
        return 0.0
    p = (c1 + c2) / (n1 + n2)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2)) if 0 < p < 1 else 0
    return ((c1 / n1) - (c2 / n2)) / se if se else 0.0


def evaluate_experiment(db: Session, agent: Agent, business: Business, min_visitors: int = 150) -> dict | None:
    """Pick a headline winner when one variant is better at ~95% confidence."""
    site = dict(business.site or {})
    if site.get("winner"):
        return None
    f = funnel(db, business.id, days=60)["variants"]
    a, b = f["a"], f["b"]
    if a["visitors"] < min_visitors or b["visitors"] < min_visitors:
        return None
    z = _z_test(a["clicks"], a["visitors"], b["clicks"], b["visitors"])
    if abs(z) < 1.96:
        return None
    winner = "a" if z > 0 else "b"
    site["winner"] = winner
    business.site = site
    memory.remember(db, agent.id, "experiment", "landing headline A/B",
                    f"winner={winner}: '{site['copy'][f'headline_{winner}']}' vs "
                    f"'{site['copy']['headline_' + ('b' if winner == 'a' else 'a')]}' (z={z:.2f}, {f})",
                    outcome="worked", business_id=business.id, weight=1.5)
    ops.record(db, "sales.ab_winner", f"Headline {winner} wins (z={z:.2f})", agent_id=agent.id, business_id=business.id)
    return {"winner": winner, "z": z}


def diagnose(db: Session, business: Business) -> list[str]:
    """Plain rules turning funnel data into actions for the growth/sales agents."""
    f = funnel(db, business.id)
    issues = []
    if f["visitors"] < 50:
        issues.append("traffic: fewer than 50 human visitors in 30 days -> prioritise SEO content and community distribution")
    elif f["click_rate"] < 0.02:
        issues.append("landing: <2% of visitors click checkout -> test new headline/offer, add preview")
    elif f["checkout_clicks"] >= 20 and f["sales"] == 0:
        issues.append("checkout: clicks but no sales -> verify checkout page/price; consider lower launch price")
    return issues
