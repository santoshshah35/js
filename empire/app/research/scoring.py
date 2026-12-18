"""Deterministic opportunity scoring.

The model proposes opportunities; this module scores them from the *evidence
actually collected*, so a persuasive-sounding idea with thin evidence scores
low. Hard filters reject physical products and high-liability niches.
"""
from __future__ import annotations

import math
import re
from datetime import timedelta

from app.models import Evidence, utcnow

BUILDABLE_KINDS = {"guide", "spreadsheet_template", "web_tool"}

PHYSICAL = re.compile(r"\b(ship(ping)?|inventory|warehouse|manufactur\w*|print[- ]on[- ]demand|physical (product|goods)|"
                      r"dropship\w*|merch(andise)?|packaging|courier|fulfil(l)?ment center)\b", re.I)
HIGH_LIABILITY = re.compile(r"\b(medical (advice|diagnos\w*)|diagnos(e|is) (disease|illness)|legal advice|"
                            r"investment (advice|signals)|trading signals|crypto signals|gambling|betting tips|"
                            r"adult content|weight[- ]loss pills|guaranteed (income|returns))\b", re.I)
PAIN = re.compile(r"(frustrat|annoy|hate|wish there|looking for|is there (a|an|any)|struggl|how do (i|you)|"
                  r"need (a|an|help)|manual(ly)?|waste of time|tedious|spreadsheet|template|keep track|"
                  r"too expensive|overpriced|alternative to|can't find)", re.I)
WTP = re.compile(r"(\bpay\b|paid|\$\d|price|pricing|subscription|worth (it|the money)|budget|invoice|client|"
                 r"business|freelanc|agency|small business|bought|purchase)", re.I)

WEIGHTS = {"demand": 0.25, "pain": 0.20, "willingness_to_pay": 0.15, "competition": 0.10,
           "feasibility": 0.20, "recency": 0.05, "acquisition": 0.05}


def hard_filter(text: str, kind: str) -> str | None:
    if PHYSICAL.search(text):
        return "requires physical goods or fulfilment (zero-physical-product policy)"
    if HIGH_LIABILITY.search(text):
        return "high-liability niche (regulated advice / misleading-claims risk)"
    if kind not in BUILDABLE_KINDS:
        return f"product kind '{kind}' is not yet buildable autonomously by this system"
    return None


def score(opp: dict, evidence: list[Evidence], *, budget_usd: float) -> tuple[float, dict]:
    n = len(evidence)
    sources = {e.source for e in evidence}
    engagement = sum(max(e.engagement, 0) for e in evidence)
    corpus = [f"{e.title} {e.text}" for e in evidence]

    demand = min(100.0, 6 * min(n, 10) + 8 * len(sources) + 6 * math.log10(1 + engagement))
    pain_hits = sum(1 for t in corpus if PAIN.search(t))
    pain = 100.0 * pain_hits / n if n else 0.0
    wtp_hits = sum(1 for t in corpus if WTP.search(t))
    price = float(opp.get("price_usd") or 0)
    price_fit = 100.0 if 7 <= price <= 79 else 60.0 if 79 < price <= 199 else 30.0 if price > 0 else 0.0
    wtp = 0.5 * price_fit + 0.5 * (100.0 * wtp_hits / n if n else 0.0)

    comps = opp.get("competitors") or []
    with_gaps = sum(1 for c in comps if (c.get("weakness") or "").strip())
    if not comps:
        competition = 40.0  # no competitors found => unproven market, not a free win
    else:
        competition = min(100.0, 40 + 15 * with_gaps) - max(0, len(comps) - 6) * 5

    kind_ok = opp.get("product_kind") in BUILDABLE_KINDS
    dev_cost = float(opp.get("dev_cost_usd") or 0)
    days = float(opp.get("time_to_launch_days") or 30)
    feasibility = 0.0 if not kind_ok else max(0.0, 100 - (40 if dev_cost > budget_usd else 0) - min(40, days * 2))

    cutoff = utcnow() - timedelta(days=365)
    dated = [e for e in evidence if e.published_at]
    recency = 100.0 * sum(1 for e in dated if e.published_at >= cutoff) / len(dated) if dated else 50.0

    acquisition = (50.0 if (opp.get("acquisition") or "").strip() else 0.0) + \
        (50.0 if any(e.source == "google_suggest" for e in evidence) else 0.0)

    parts = {"demand": demand, "pain": pain, "willingness_to_pay": wtp, "competition": competition,
             "feasibility": feasibility, "recency": recency, "acquisition": acquisition}
    total = sum(WEIGHTS[k] * v for k, v in parts.items())
    breakdown = {k: round(v, 1) for k, v in parts.items()}
    breakdown.update({"evidence_count": n, "distinct_sources": len(sources), "total_engagement": engagement})
    return round(total, 1), breakdown
