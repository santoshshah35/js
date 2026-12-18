"""Growth agent: organic acquisition first.

* Keyword research from Google Autocomplete around the product's keywords.
* Writes genuinely useful SEO articles and auto-publishes them to the
  business's own site (an owned channel the system is permitted to publish to).
* Drafts social posts and community-answer ideas -- these go to the owner's
  approval queue, because third-party communities have self-promotion rules
  and posting needs the owner's accounts. No spam, no fake reviews.
"""
from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy.orm import Session

from app import llm, memory, ops
from app.models import Agent, Business, ContentPiece, Opportunity, Product, utcnow
from app.policy import get_policy
from app.products.builder import slugify
from app.products.qa import PLACEHOLDER
from app.research.sources import Sources

ARTICLE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["title", "markdown"],
    "properties": {"title": {"type": "string"}, "markdown": {"type": "string"}},
}
SOCIAL_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["posts"],
    "properties": {"posts": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["channel", "text", "where"],
        "properties": {"channel": {"type": "string"}, "text": {"type": "string"}, "where": {"type": "string"}}}}},
}


def keyword_ideas(opp: Opportunity, sources: Sources) -> list[str]:
    ideas: list[str] = []
    for kw in (opp.keywords or [])[:4]:
        try:
            ideas += [e.title for e in sources.google_suggest(kw)]
        except Exception:
            pass
        ideas.append(kw)
    seen, out = set(), []
    for k in ideas:
        k = k.strip().lower()
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out[:30]


def articles_this_week(db: Session, business_id: str) -> int:
    return db.query(ContentPiece).filter(ContentPiece.business_id == business_id, ContentPiece.kind == "article",
                                         ContentPiece.created_at >= utcnow() - timedelta(days=7)).count()


def write_article(db: Session, agent: Agent, business: Business, opp: Opportunity, product: Product,
                  sources: Sources) -> ContentPiece | None:
    done = {c.keyword for c in db.query(ContentPiece).filter(ContentPiece.business_id == business.id).all()}
    ideas = [k for k in keyword_ideas(opp, sources) if k not in done]
    if not ideas:
        return None
    keyword = ideas[0]
    lessons = memory.recall_text(db, agent.id, ("experiment", "lesson"), limit=8)
    data = llm.call(db, agent, business=business, purpose="growth:article", system=(
        "You write genuinely helpful, original, accurate SEO articles. The article must fully answer the "
        "searcher's question on its own; the product mention is a brief, honest note near the end."),
        prompt=(f"Target search query: '{keyword}'\nReader: {opp.audience}\nTheir problem: {opp.problem}\n"
                f"Our product (mention once, honestly): {product.name} -- {business.site['copy']['subheadline']}\n"
                f"Lessons from past content: {lessons}\n"
                "Write 900-1500 words of Markdown starting with '# <title>'. Practical steps, an example, no "
                "invented statistics, no fake quotes."),
        schema=ARTICLE_SCHEMA, max_tokens=5000)["data"]
    body = data["markdown"]
    if len(body.split()) < 600 or PLACEHOLDER.search(body):
        ops.record(db, "growth.article_rejected", f"Article for '{keyword}' failed checks", level="warn",
                   agent_id=agent.id, business_id=business.id)
        return None
    base, slug, n = slugify(data["title"]), slugify(data["title"]), 1
    while db.query(ContentPiece).filter(ContentPiece.business_id == business.id, ContentPiece.slug == slug).first():
        n += 1
        slug = f"{base}-{n}"
    piece = ContentPiece(business_id=business.id, kind="article", channel="site", slug=slug,
                         title=re.sub(r"^#\s*", "", data["title"])[:300], body=body, keyword=keyword, status="published")
    db.add(piece)
    ops.record(db, "growth.published", f"Published article '{piece.title}'", agent_id=agent.id, business_id=business.id)
    return piece


def draft_social(db: Session, agent: Agent, business: Business, opp: Opportunity, product: Product) -> list[ContentPiece]:
    data = llm.call(db, agent, business=business, purpose="growth:social", system=(
        "You draft honest, non-spammy social posts that lead with value. Never fake reviews or urgency."),
        prompt=(f"Product: {product.name} for {opp.audience}. Problem: {opp.problem}. "
                f"Landing page: /s/{business.slug}/. Suggested channels from research: {opp.acquisition}\n"
                "Draft 4 posts (channels among x, linkedin, reddit, indie_hackers). For community channels, write a "
                "helpful standalone answer/tip and name the specific community in 'where'; mention the product "
                "only if that community's rules allow self-promotion."),
        schema=SOCIAL_SCHEMA, max_tokens=2500)["data"]
    out = []
    for p in data["posts"][:6]:
        piece = ContentPiece(business_id=business.id, kind="social_post", channel=p["channel"][:40],
                             title=f"{p['channel']} -> {p['where']}"[:300], body=p["text"], status="needs_approval")
        db.add(piece)
        out.append(piece)
    db.flush()
    return out


def run(db: Session, agent: Agent, business: Business, opp: Opportunity, product: Product,
        sources: Sources | None = None) -> dict:
    policy = get_policy(db)
    sources = sources or Sources()
    result = {"articles": 0, "social_drafts": 0}
    if articles_this_week(db, business.id) < policy["articles_per_week"]:
        if write_article(db, agent, business, opp, product, sources):
            result["articles"] = 1
    pending = db.query(ContentPiece).filter(ContentPiece.business_id == business.id,
                                            ContentPiece.status == "needs_approval").count()
    if pending == 0:
        result["social_drafts"] = len(draft_social(db, agent, business, opp, product))
    return result
