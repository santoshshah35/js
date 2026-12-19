"""Business Builder Agent: plan -> brand -> product -> landing page -> payment link."""
from __future__ import annotations

import os
from html import escape
import secrets

from sqlalchemy import select

from app import config
from app.agents.common import STR, arr, mock_mode, strict_schema, workspace
from app.core import activity, notify
from app.integrations import hosting, sites, stripe_client
from app.llm import complete_json
from app.models import Agent, Business, Opportunity
from app.safety import require_approval, require_permission

SECTION = strict_schema({"heading": STR, "paragraphs": arr(STR), "bullets": arr(STR)})

PLAN_SCHEMA = strict_schema({
    "brand_name": STR, "tagline": STR, "headline": STR, "subheadline": STR, "cta": STR,
    "seo_title": STR, "meta_description": STR, "keywords": arr(STR), "benefits": arr(STR),
    "faq": arr(strict_schema({"q": STR, "a": STR})),
    "product_outline": arr(strict_schema({"heading": STR, "summary": STR})),
    "target_customer": STR, "positioning_vs_competitors": STR, "marketing_plan": arr(STR),
    "success_metrics": arr(STR),
})
PRODUCT_SCHEMA = strict_schema({"title": STR, "sections": arr(SECTION)})

PLAN_SYSTEM = """You are the business builder agent. Turn the opportunity into a concise business plan and
landing-page copy. Copy must be honest: no fake testimonials, no invented statistics, no income guarantees,
no urgency tricks, no claims the product cannot back up. Brand names must be original (no trademarks)."""
PRODUCT_SYSTEM = """You write the actual digital product a customer pays for. It must be genuinely useful,
specific and actionable, practical rather than generic, and match the promised outline exactly.
No regulated advice (medical/legal/financial). Write the complete product, not a summary."""


def run(s, agent: Agent, task) -> dict:
    opp = s.scalar(select(Opportunity).where(Opportunity.agent_id == agent.id, Opportunity.status == "selected")
                   .order_by(Opportunity.id.desc()))
    if opp is None:
        agent.stage = "research"
        return {"error": "no selected opportunity; back to research"}
    biz = s.scalar(select(Business).where(Business.opportunity_id == opp.id))
    if biz is None:
        if not opp.scores.get("fully_automatable"):
            # selling a service someone must deliver is a commitment the owner has to approve
            require_approval(s, agent.id, "human_fulfilled_service", opportunity_id=opp.id)
        plan = complete_json(s, agent, "builder", "business_plan", PLAN_SYSTEM,
                             f"Opportunity: {opp.title}\nNiche: {opp.niche}\nDescription: {opp.description}\n"
                             f"Offer: {opp.offer}\nPrice: ${opp.price_usd:.0f}\nDetails: {opp.scores}",
                             PLAN_SCHEMA)
        slug = sites.slugify(plan["brand_name"])
        if s.scalar(select(Business).where(Business.slug == slug)):
            slug = f"{slug}-{secrets.token_hex(2)}"
        biz = Business(agent_id=agent.id, opportunity_id=opp.id, name=plan["brand_name"][:120], slug=slug,
                       niche=opp.niche, category=opp.category, plan=plan, price_usd=opp.price_usd,
                       simulated=mock_mode(), launch_steps={"plan": True})
        s.add(biz)
        s.flush()
        activity(s, agent.id, "build", f"Wrote the business plan and brand: '{biz.name}' - {plan['tagline']}",
                 business_id=biz.id)

    steps = dict(biz.launch_steps)
    if not steps.get("product"):
        require_permission(s, "builder", "generate_product", agent.id)
        product = complete_json(s, agent, "builder", "product", PRODUCT_SYSTEM,
                                f"Product: {biz.name} — {biz.plan['tagline']}\nCustomer: {biz.plan['target_customer']}\n"
                                f"Outline to deliver in full: {biz.plan['product_outline']}", PRODUCT_SCHEMA)
        biz.product_html = f"<h1>{escape(product['title'])}</h1>" + sites.render_sections(product["sections"])
        path = os.path.join(workspace(agent), "products", f"{biz.slug}.html")  # copy in the agent's workspace
        with open(path, "w") as f:
            f.write(biz.product_html)
        steps["product"] = True
        activity(s, agent.id, "build", f"Wrote the product people will buy ({len(product['sections'])} "
                 f"section{'' if len(product['sections']) == 1 else 's'})",
                 business_id=biz.id)

    biz.launch_steps = steps
    if not steps.get("payment"):
        mode = stripe_client.delivery_mode()
        if config.settings.stripe_secret_key and mode:
            require_permission(s, "builder", "stripe_create_payment_link", agent.id)
            link = stripe_client.create_payment_link(biz)
            biz.stripe_product_id, biz.stripe_price_id = link["product_id"], link["price_id"]
            biz.payment_link_id, biz.payment_link_url = link["link_id"], link["url"]
            steps["payment"], steps["delivery"] = True, link["delivery"]
            activity(s, agent.id, "build", f"Set up Stripe checkout at ${biz.price_usd:.0f}", business_id=biz.id)
        elif not steps.get("payment_notice"):
            why = ("set STRIPE_SECRET_KEY" if not config.settings.stripe_secret_key else
                   "no way to deliver the product: make PUBLIC_BASE_URL a public https URL or configure SMTP")
            notify(s, f"Business '{biz.name}' is ready but cannot take payments: {why}.", "warn")
            steps["payment_notice"] = True
        biz.launch_steps = steps

    require_permission(s, "builder", "publish_site", agent.id)
    hosting.publish_site(s, biz)
    activity(s, agent.id, "publish", f"Published the website: {biz.site_url}" + (
        "" if biz.launch_steps.get("payment") else " (can't take payments until Stripe is set up)"),
             business_id=biz.id)
    steps = dict(biz.launch_steps)
    steps["analytics"] = config.settings.site_host == "local" or config.settings.api_is_public
    biz.launch_steps = steps
    biz.status = "live" if steps.get("payment") else "site_published"
    agent.stage = "operating"
    notify(s, f"Business '{biz.name}' {biz.status}: {biz.site_url}")
    return {"business_id": biz.id, "status": biz.status, "url": biz.site_url}
