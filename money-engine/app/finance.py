"""Ledger, P&L, treasury allocation, profit share and fraud checks."""
from __future__ import annotations

import statistics
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app import config
from app.core import audit, get_policy, notify
from app.models import Agent, Transaction, now

OPERATING_KINDS = ("revenue", "expense", "refund")


def include_simulated() -> bool:
    """Simulated records only ever count in development mode."""
    return not config.settings.is_production


def _sum(s, *conds) -> float:
    q = select(func.coalesce(func.sum(Transaction.amount), 0.0)).where(*conds)
    if not include_simulated():
        q = q.where(Transaction.simulated.is_(False))
    return float(s.scalar(q))


def agent_pnl(s, agent_id: int) -> dict:
    a = Transaction.agent_id == agent_id
    rev = _sum(s, a, Transaction.kind == "revenue")
    refunds = _sum(s, a, Transaction.kind == "refund")
    exp = _sum(s, a, Transaction.kind == "expense")
    t_in = _sum(s, a, Transaction.kind == "transfer_in")
    t_out = _sum(s, a, Transaction.kind == "transfer_out")
    operating = rev - refunds - exp
    return {
        "revenue": rev, "refunds": refunds, "expenses": exp,
        "transfer_in": t_in, "transfer_out": t_out,
        "operating_profit": operating, "net": operating + t_in - t_out,
    }


def real_revenue(s, agent_id: int | None = None) -> float:
    """Revenue that is NOT simulated, regardless of mode."""
    q = select(func.coalesce(func.sum(Transaction.amount), 0.0)).where(
        Transaction.kind == "revenue", Transaction.simulated.is_(False)
    )
    if agent_id is not None:
        q = q.where(Transaction.agent_id == agent_id)
    return float(s.scalar(q))


def totals(s) -> dict:
    rev = _sum(s, Transaction.kind == "revenue")
    refunds = _sum(s, Transaction.kind == "refund")
    exp = _sum(s, Transaction.kind == "expense")
    api = _sum(s, Transaction.kind == "expense", Transaction.category == "llm_api")
    infra = _sum(s, Transaction.kind == "expense", Transaction.category.in_(["infra", "payment_fees"]))
    return {"revenue": rev, "refunds": refunds, "expenses": exp, "net_profit": rev - refunds - exp,
            "api_costs": api, "infra_costs": infra}


def treasury(s) -> dict:
    """Split of system net profit by policy and what is available for expansion."""
    pol = get_policy(s)
    t = totals(s)
    net = max(0.0, t["net_profit"])
    reinvest_pool = net * pol.reinvest_pct / 100
    operating_pool = net * pol.operating_pct / 100
    owner_pool = net * pol.owner_pct / 100
    allocated = float(s.scalar(
        select(func.coalesce(func.sum(Agent.budget), 0.0)).where(Agent.parent_id.is_not(None))
    ))
    exp_30d = _sum(s, Transaction.kind == "expense", Transaction.created_at >= now() - timedelta(days=30))
    return {
        **t,
        "reinvest_pool": reinvest_pool,
        "operating_reserve": operating_pool,
        "owner_withdrawable": owner_pool,
        "allocated_to_spawned_agents": allocated,
        "available_reinvestment": max(0.0, reinvest_pool - allocated),
        "expenses_30d": exp_30d,
        "operating_expenses_covered": operating_pool >= exp_30d,
        "includes_simulated": include_simulated(),
    }


def record(s, *, agent_id: int, kind: str, category: str, amount: float, source: str,
           business_id: int | None = None, external_id: str | None = None,
           description: str = "", simulated: bool = False) -> Transaction | None:
    """Insert a ledger row. Idempotent on (source, external_id). Returns None for duplicates."""
    if simulated and config.settings.is_production:
        raise RuntimeError("simulated transactions are forbidden in production mode")
    if external_id:
        dup = s.scalar(select(Transaction).where(Transaction.source == source,
                                                 Transaction.external_id == external_id))
        if dup:
            return None
    tx = Transaction(agent_id=agent_id, business_id=business_id, kind=kind, category=category,
                     amount=round(float(amount), 6), source=source, external_id=external_id,
                     description=description, simulated=simulated)
    try:
        with s.begin_nested():
            s.add(tx)
            s.flush()
    except IntegrityError:
        return None
    if kind == "revenue":
        fraud_check(s, tx)
    audit(s, f"finance:{source}", f"ledger:{kind}", agent_id=agent_id, amount=amount,
          category=category, simulated=simulated, tx=tx.id)
    return tx


def fraud_check(s, tx: Transaction) -> None:
    """Flag revenue that looks anomalous: large spikes vs history, or refund-heavy businesses."""
    prior = s.scalars(select(Transaction.amount).where(
        Transaction.business_id == tx.business_id, Transaction.kind == "revenue", Transaction.id != tx.id
    )).all()
    reasons = []
    if len(prior) >= 5 and tx.amount > 10 * statistics.median(prior):
        reasons.append("amount >10x business median")
    if tx.business_id:
        refunds = _sum(s, Transaction.business_id == tx.business_id, Transaction.kind == "refund")
        rev = _sum(s, Transaction.business_id == tx.business_id, Transaction.kind == "revenue")
        if rev > 0 and refunds / rev > 0.3:
            reasons.append("refund ratio >30%")
    recent = s.scalar(select(func.count(Transaction.id)).where(
        Transaction.business_id == tx.business_id, Transaction.kind == "revenue",
        Transaction.created_at >= now() - timedelta(minutes=10)))
    if recent and recent > 20:
        reasons.append("velocity: >20 sales in 10 min")
    if reasons:
        tx.flagged = True
        tx.flag_reason = "; ".join(reasons)
        notify(s, f"Fraud check flagged tx #{tx.id} (${tx.amount:.2f}): {tx.flag_reason}", "warn")


def apply_profit_share(s, agent: Agent) -> float:
    """Move parent_profit_share_pct of a child's cumulative operating profit to its parent."""
    if agent.parent_id is None:
        return 0.0
    pol = get_policy(s)
    pnl = agent_pnl(s, agent.id)
    owed = max(0.0, pnl["operating_profit"]) * pol.parent_profit_share_pct / 100
    due = round(owed - pnl["transfer_out"], 2)
    if due < 0.01:
        return 0.0
    sim = include_simulated() and pnl["operating_profit"] > real_revenue(s, agent.id)
    stamp = now().isoformat()
    record(s, agent_id=agent.id, kind="transfer_out", category="profit_share", amount=due, source="system",
           external_id=f"ps-out-{agent.id}-{stamp}", description=f"profit share to agent {agent.parent_id}",
           simulated=sim)
    record(s, agent_id=agent.parent_id, kind="transfer_in", category="profit_share", amount=due, source="system",
           external_id=f"ps-in-{agent.id}-{stamp}", description=f"profit share from agent {agent.id}",
           simulated=sim)
    return due
