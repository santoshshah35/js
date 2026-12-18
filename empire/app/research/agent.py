"""Autonomous market-research agent.

Pipeline:  plan queries -> collect real evidence -> synthesise opportunities
(each must cite collected evidence) -> verify competitors with live web search
-> deterministic scoring -> select the strongest candidate.

Opportunities citing evidence that was not actually collected are dropped.
Competitors whose URL was not returned by the live search are dropped.
"""
from __future__ import annotations

from urllib.parse import urlparse

from sqlalchemy.orm import Session

from app import config, llm, memory, ops
from app.models import Agent, Business, Evidence, Opportunity
from app.policy import get_policy
from app.research import scoring
from app.research.sources import Sources

SYSTEM = (
    "You are the market-research agent of an autonomous digital-products company. "
    "You only consider products that are created and delivered 100% online (no shipping, inventory or "
    "manufacturing). The company can currently build three product kinds end-to-end: "
    "'guide' (a practical ebook/handbook delivered as HTML+Markdown), 'spreadsheet_template' "
    "(an .xlsx workbook with working formulas), and 'web_tool' (a single-page browser tool/calculator). "
    "Be evidence-driven and conservative; never invent data, numbers or sources."
)

QUERY_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["queries", "stack_sites", "rationale"],
    "properties": {
        "queries": {"type": "array", "items": {"type": "string"}},
        "stack_sites": {"type": "array", "items": {"type": "string"}},
        "rationale": {"type": "string"},
    },
}

_OPP_PROPS = {
    "title": {"type": "string"}, "product_kind": {"type": "string", "enum": sorted(scoring.BUILDABLE_KINDS)},
    "concept": {"type": "string"}, "audience": {"type": "string"}, "problem": {"type": "string"},
    "evidence_ids": {"type": "array", "items": {"type": "string"}},
    "evidence_summary": {"type": "string"}, "price_usd": {"type": "number"},
    "revenue_model": {"type": "string"}, "acquisition": {"type": "string"},
    "dev_cost_usd": {"type": "number"}, "time_to_launch_days": {"type": "number"},
    "risks": {"type": "string"}, "advantage": {"type": "string"}, "next_action": {"type": "string"},
    "keywords": {"type": "array", "items": {"type": "string"}},
}
OPP_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["opportunities"],
    "properties": {"opportunities": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": list(_OPP_PROPS), "properties": _OPP_PROPS}}},
}


class ResearchInsufficient(RuntimeError):
    pass


def plan_queries(db: Session, agent: Agent, business: Business) -> dict:
    past = memory.recall_text(db, agent.id, ("lesson", "failure", "playbook"))
    taken = [o.title for o in db.query(Opportunity).filter(Opportunity.status == "selected").all()]
    prompt = (
        f"Agent objective: {agent.objective or 'find a profitable digital product niche'}\n"
        f"Lessons from memory:\n{past}\n"
        f"Niches already taken by sibling businesses (avoid duplicates): {taken or 'none'}\n\n"
        "Propose 6-8 short search queries that surface people complaining about a recurring problem, asking "
        "for a tool/template, or paying for a poor solution, e.g. 'spreadsheet to track ...', "
        "'is there a template for ...', 'alternative to ... too expensive'. Also choose 1-3 Stack Exchange "
        "site slugs (e.g. webapps, superuser, freelancing, pm, money) that fit. Return JSON."
    )
    res = llm.call(db, agent, business=business, purpose="research:plan_queries", system=SYSTEM,
                   prompt=prompt, schema=QUERY_SCHEMA, max_tokens=2000)
    return res["data"]


def collect(db: Session, agent: Agent, queries: list[str], stack_sites: list[str],
            sources: Sources) -> tuple[list[Evidence], list[str]]:
    seen = {u for (u,) in db.query(Evidence.url).filter(Evidence.agent_id == agent.id).all()}
    rows, errors = [], []
    for q in queries[:8]:
        rep = sources.gather(q, tuple(stack_sites[:3]) or ("webapps",))
        errors += rep.errors
        for it in rep.items:
            if it.url in seen or not (it.title or it.text):
                continue
            seen.add(it.url)
            ev = Evidence(agent_id=agent.id, source=it.source, query=q, url=it.url, title=it.title,
                          text=it.text, engagement=it.engagement, published_at=it.published_at)
            db.add(ev)
            rows.append(ev)
    db.flush()
    return rows, errors


def synthesise(db: Session, agent: Agent, business: Business, evidence: list[Evidence]) -> list[dict]:
    digest = "\n".join(
        f"[{e.id}] ({e.source}, engagement={e.engagement}) {e.title} :: {e.text[:280]}" for e in evidence[:150])
    prompt = (
        "Below is evidence collected today from public sources. Identify up to 5 digital-product "
        "opportunities that are directly supported by it. Rules:\n"
        "- every opportunity must cite at least 3 evidence ids from the list (use the exact ids);\n"
        "- evidence_summary must describe only what the cited evidence says;\n"
        "- price_usd is a realistic one-time price; dev_cost_usd is the estimated AI/API cost to build "
        "(typically 1-10 USD for these kinds); time_to_launch_days counts autonomous build time;\n"
        "- acquisition names concrete organic channels (SEO keywords, specific communities, free tool);\n"
        "- keywords: 3-6 search phrases buyers would type;\n"
        "- do NOT propose anything requiring physical goods, regulated advice, or guaranteed outcomes.\n\n"
        f"EVIDENCE:\n{digest}"
    )
    res = llm.call(db, agent, business=business, purpose="research:synthesise", system=SYSTEM,
                   prompt=prompt, schema=OPP_SCHEMA, max_tokens=8000)
    return res["data"].get("opportunities", [])


def research_competitors(db: Session, agent: Agent, business: Business, opp: dict) -> list[dict]:
    """Live web search for competing products. Keeps only competitors whose URL host was
    actually returned by the search tool."""
    prompt = (
        f"Search the web for existing products that compete with: '{opp['title']}' -- {opp['concept']} "
        f"for {opp['audience']}. Look at marketplaces (Etsy digital downloads, Gumroad, Notion/template "
        "galleries, Chrome Web Store, app directories) and their reviews. Return ONLY JSON: "
        '{"competitors":[{"name":"","url":"","price":"","weakness":""}]} with up to 6 entries, using URLs '
        "exactly as found. weakness = a gap or complaint you actually saw; empty string if none."
    )
    res = llm.call(db, agent, business=business, purpose="research:competitors", system=SYSTEM,
                   prompt=prompt, web_search=True, max_tokens=4000)
    hosts = {urlparse(s["url"]).netloc.lower().removeprefix("www.") for s in res.get("sources", [])}
    out = []
    for c in (res.get("data") or {}).get("competitors", []):
        host = urlparse(c.get("url", "")).netloc.lower().removeprefix("www.")
        if host and host in hosts:
            out.append({k: str(c.get(k, ""))[:300] for k in ("name", "url", "price", "weakness")})
    return out


def run(db: Session, agent: Agent, business: Business, sources: Sources | None = None) -> Opportunity | None:
    policy = get_policy(db)
    sources = sources or Sources()
    plan = plan_queries(db, agent, business)
    ops.record(db, "research.plan", f"Planned {len(plan['queries'])} queries", agent_id=agent.id,
               business_id=business.id, data=plan)

    evidence, errors = collect(db, agent, plan["queries"], plan.get("stack_sites", []), sources)
    if errors:
        ops.record(db, "research.source_errors", f"{len(errors)} source fetches failed", level="warn",
                   agent_id=agent.id, business_id=business.id, data={"errors": errors[:20]})
    if len(evidence) < 10:
        raise ResearchInsufficient(f"only {len(evidence)} new evidence items collected; errors={errors[:3]}")

    by_id = {e.id: e for e in evidence}
    proposals = synthesise(db, agent, business, evidence)
    created: list[Opportunity] = []
    for p in proposals:
        cited = [by_id[i] for i in p.get("evidence_ids", []) if i in by_id]
        text = " ".join(str(p.get(k, "")) for k in ("title", "concept", "problem", "audience"))
        reason = scoring.hard_filter(text, p.get("product_kind", ""))
        if not reason and len(cited) < policy["min_evidence_per_opportunity"]:
            reason = f"only {len(cited)} verifiable evidence citations"
        competitors = []
        if not reason and config.settings.research_web_search:
            try:
                competitors = research_competitors(db, agent, business, p)
            except llm.BudgetExceeded:
                raise
            except Exception as exc:
                ops.record(db, "research.competitors_failed", str(exc)[:300], level="warn",
                           agent_id=agent.id, business_id=business.id)
        p["competitors"] = competitors
        total, breakdown = scoring.score(p, cited, budget_usd=business.budget_limit_usd)
        opp = Opportunity(
            agent_id=agent.id, title=p["title"][:200], product_kind=p["product_kind"], concept=p["concept"],
            audience=p["audience"], problem=p["problem"], evidence_ids=[e.id for e in cited],
            evidence_summary=p["evidence_summary"], competitors=competitors, price_usd=p["price_usd"],
            revenue_model=p["revenue_model"], acquisition=p["acquisition"], dev_cost_usd=p["dev_cost_usd"],
            time_to_launch_days=p["time_to_launch_days"], risks=p["risks"], advantage=p["advantage"],
            next_action=p["next_action"], keywords=p.get("keywords", [])[:8],
            score=0.0 if reason else total, score_breakdown=breakdown,
            status="rejected" if reason else "candidate", rejection_reason=reason)
        db.add(opp)
        created.append(opp)
    db.flush()

    viable = sorted((o for o in created if o.status == "candidate"), key=lambda o: o.score, reverse=True)
    best = viable[0] if viable and viable[0].score >= policy["opportunity_min_score"] else None
    if best:
        best.status = "selected"
        business.opportunity_id = best.id
        memory.remember(db, agent.id, "fact", f"selected opportunity: {best.title}",
                        f"score {best.score} {best.score_breakdown}", business_id=business.id)
    else:
        memory.remember(db, agent.id, "failure", "research round produced no opportunity above threshold",
                        f"queries={plan['queries']}; best={viable[0].score if viable else None}",
                        outcome="failed", business_id=business.id)
    ops.record(db, "research.done",
               f"{len(created)} opportunities, {len(viable)} viable, selected={best.title if best else None}",
               agent_id=agent.id, business_id=business.id)
    return best
