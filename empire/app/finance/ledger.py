"""Finance agent: per-business P&L and profit allocation.

Net profit = real revenue (non-test, non-refunded, in USD cents) - platform fees
             - all expenses (API, hosting, marketing, domains, other).
Positive cumulative net profit is split by policy into reinvestment, operating
reserve and owner-distributable shares. Capital already granted to child
agents is subtracted from the reinvestment pool, so money is never spent twice.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app import config
from app.models import Business, CapitalGrant, Expense, Sale, utcnow
from app.policy import get_policy


def pnl(db: Session, business_id: str) -> dict:
    sales = db.query(Sale).filter(Sale.business_id == business_id, Sale.is_test.is_(False)).all()
    real = [s for s in sales if not s.refunded and s.currency == "USD"]
    non_usd = [s for s in sales if not s.refunded and s.currency != "USD"]
    gross = sum(s.amount_cents for s in real) / 100
    fees = sum(s.fee_cents for s in real) / 100
    exp_rows = db.query(Expense.category, func.sum(Expense.amount_usd)).filter(
        Expense.business_id == business_id).group_by(Expense.category).all()
    expenses = {c: float(v or 0) for c, v in exp_rows}
    total_exp = sum(expenses.values())
    net = gross - fees - total_exp
    return {
        "sales_count": len(real), "refunds": sum(1 for s in sales if s.refunded),
        "non_usd_sales_excluded": len(non_usd),
        "gross_revenue_usd": round(gross, 2), "platform_fees_usd": round(fees, 2),
        "fees_estimated": any(s.fee_is_estimate for s in real),
        "expenses_usd": {k: round(v, 4) for k, v in expenses.items()}, "total_expenses_usd": round(total_exp, 4),
        "net_profit_usd": round(net, 2),
    }


def allocation(db: Session, business_id: str, policy: dict | None = None) -> dict:
    policy = policy or get_policy(db)
    p = pnl(db, business_id)
    distributable = max(0.0, p["net_profit_usd"])
    granted = float(db.query(func.coalesce(func.sum(CapitalGrant.amount_usd), 0.0))
                    .filter(CapitalGrant.from_business_id == business_id).scalar())
    reinvest = distributable * policy["reinvest_pct"] / 100
    return {
        **p,
        "reinvest_total_usd": round(reinvest, 2),
        "reinvest_granted_usd": round(granted, 2),
        "reinvest_available_usd": round(max(0.0, reinvest - granted), 2),
        "reserve_usd": round(distributable * policy["reserve_pct"] / 100, 2),
        "owner_distributable_usd": round(distributable * policy["owner_pct"] / 100, 2),
    }


def portfolio(db: Session) -> dict:
    policy = get_policy(db)
    totals = {"gross_revenue_usd": 0.0, "platform_fees_usd": 0.0, "total_expenses_usd": 0.0, "net_profit_usd": 0.0,
              "reinvest_available_usd": 0.0, "reserve_usd": 0.0, "owner_distributable_usd": 0.0, "sales_count": 0}
    per = {}
    for biz in db.query(Business).all():
        a = allocation(db, biz.id, policy)
        per[biz.id] = a
        for k in totals:
            totals[k] += a[k]
    unattributed = float(db.query(func.coalesce(func.sum(Expense.amount_usd), 0.0))
                         .filter(Expense.business_id.is_(None)).scalar())
    totals["unattributed_expenses_usd"] = unattributed
    totals["net_profit_usd"] -= unattributed
    by_cat = dict(db.query(Expense.category, func.sum(Expense.amount_usd)).group_by(Expense.category).all())
    totals["expenses_by_category"] = {k: round(float(v or 0), 4) for k, v in by_cat.items()}
    return {"totals": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in totals.items()}, "businesses": per}


def accrue_hosting(db: Session) -> float:
    """Allocate the configured monthly hosting cost across active businesses, once per day."""
    monthly = config.settings.hosting_monthly_usd
    if monthly <= 0:
        return 0.0
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    if db.query(Expense).filter(Expense.category == "hosting", Expense.created_at >= today).first():
        return 0.0
    active = db.query(Business).filter(Business.stage.notin_(("terminated", "failed"))).all()
    daily = monthly / 30.0
    if not active:
        db.add(Expense(category="hosting", amount_usd=daily, description="hosting (no active business)", source="allocated"))
        return daily
    for biz in active:
        db.add(Expense(business_id=biz.id, category="hosting", amount_usd=daily / len(active),
                       description="daily hosting share", source="allocated"))
    db.flush()
    return daily


def daily_revenue(db: Session, days: int = 30) -> list[tuple[str, float]]:
    since = utcnow() - timedelta(days=days)
    rows = db.query(Sale).filter(Sale.is_test.is_(False), Sale.refunded.is_(False), Sale.occurred_at >= since).all()
    buckets: dict[str, float] = {}
    for i in range(days, -1, -1):
        buckets[(utcnow() - timedelta(days=i)).strftime("%Y-%m-%d")] = 0.0
    for s in rows:
        key = s.occurred_at.strftime("%Y-%m-%d")
        if key in buckets:
            buckets[key] += s.amount_cents / 100
    return list(buckets.items())
