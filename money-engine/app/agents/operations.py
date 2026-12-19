"""Operating roles for a launched business: Marketing, Sales, Support, Finance."""
from __future__ import annotations

from html import escape

from sqlalchemy import select

from app import config
from app.agents.common import BOOL, STR, arr, strict_schema
from app.core import activity, notify
from app.finance import agent_pnl, apply_profit_share
from app.integrations import email_client, hosting, sites, stripe_client
from app.llm import complete_json
from app.models import Agent, Business, ContentPiece, Delivery, Inquiry, Lead, now
from app.safety import ApprovalRequired, mark_executed, require_approval, require_permission


def _businesses(s, agent: Agent) -> list[Business]:
    return list(s.scalars(select(Business).where(Business.agent_id == agent.id,
                                                 Business.status.in_(["live", "site_published"]))))


# ---------------------------------------------------------------- Marketing
ARTICLE_SCHEMA = strict_schema({"title": STR, "target_keyword": STR,
                                "sections": arr(strict_schema({"heading": STR, "paragraphs": arr(STR),
                                                               "bullets": arr(STR)}))})
MARKETING_SYSTEM = """You are the marketing agent. Write one genuinely helpful SEO article that answers a real
search intent for the target customer and naturally mentions the product once. No keyword stuffing,
no fabricated statistics or quotes."""


def marketing(s, agent: Agent, task) -> dict:
    out = []
    for biz in _businesses(s, agent):
        existing = list(s.scalars(select(ContentPiece).where(ContentPiece.business_id == biz.id,
                                                             ContentPiece.kind == "seo_article")))
        if len(existing) >= agent.config.get("max_articles", 20):
            continue
        used = [c.title for c in existing]
        kws = [k for k in biz.plan.get("keywords", []) if all(k.lower() not in u.lower() for u in used)]
        a = complete_json(s, agent, "marketing", "article", MARKETING_SYSTEM,
                          f"Product: {biz.name} — {biz.plan.get('tagline')}\nCustomer: {biz.plan.get('target_customer')}\n"
                          f"Preferred keywords: {kws or biz.plan.get('keywords')}\nAlready written: {used}",
                          ARTICLE_SCHEMA)
        require_permission(s, "marketing", "publish_content", agent.id)
        piece = ContentPiece(business_id=biz.id, kind="seo_article", title=a["title"][:250],
                             slug=sites.slugify(a["title"]),
                             body=f"<h1>{escape(a['title'])}</h1>" + sites.render_sections(a["sections"]),
                             published=True)
        s.add(piece)
        s.flush()
        require_permission(s, "marketing", "publish_site", agent.id)
        hosting.publish_site(s, biz)
        activity(s, agent.id, "marketing", f"Published SEO article '{piece.title}'", business_id=biz.id)
        out.append(piece.id)
    return {"articles": out}


# ---------------------------------------------------------------- Sales
def sales(s, agent: Agent, task) -> dict:
    """Follow up opt-in leads (allowed) and queue cold outreach for owner approval (never automatic)."""
    sent, pending_cold = 0, 0
    for biz in _businesses(s, agent):
        if not (config.settings.api_is_public or config.settings.site_host == "local"):
            continue  # marketing email needs a working unsubscribe link on a public server
        unsub = f"{config.settings.public_base_url}/api/public/{biz.slug}/unsubscribe"
        optin = s.scalars(select(Lead).where(Lead.business_id == biz.id, Lead.consent.is_(True),
                                             Lead.unsubscribed.is_(False), Lead.stage == "new")).all()
        for lead in optin:
            if not email_client.configured() or not biz.payment_link_url:
                break
            require_permission(s, "sales", "send_email_optin", agent.id)
            email_client.send(lead.email, f"{biz.name} is available",
                              f"Hi,\n\nThanks for subscribing. {biz.plan.get('tagline', '')}\n\n"
                              f"{biz.site_url}", marketing=True, unsubscribe_url=f"{unsub}?e={lead.email}")
            lead.stage = "contacted"
            sent += 1
        cold = s.scalars(select(Lead).where(Lead.business_id == biz.id, Lead.consent.is_(False),
                                            Lead.source == "owner_import", Lead.stage == "new")).all()
        if cold:
            ids = sorted(lead.id for lead in cold)
            require_permission(s, "sales", "send_email_cold", agent.id)
            try:
                appr = require_approval(s, agent.id, "send_email_cold", business_id=biz.id, lead_ids=ids)
            except ApprovalRequired:  # wait for the owner
                pending_cold += len(ids)
                continue
            if email_client.configured():
                for lead in cold:
                    email_client.send(lead.email, f"{biz.name}", f"Hi,\n\n{biz.plan.get('subheadline', '')}\n\n"
                                      f"{biz.site_url}", marketing=True,
                                      unsubscribe_url=f"{unsub}?e={lead.email}")
                    lead.stage = "contacted"
                    sent += 1
                mark_executed(s, appr)
    if sent:
        activity(s, agent.id, "sales", f"Emailed {sent} interested customer(s)")
    funnel = [{"business": b.name, "views": b.page_views, "checkout_clicks": b.checkout_clicks,
               "leads": len(s.scalars(select(Lead).where(Lead.business_id == b.id)).all())} for b in _businesses(s, agent)]
    return {"emails_sent": sent, "cold_leads_awaiting_approval": pending_cold, "funnel": funnel}


# ---------------------------------------------------------------- Support
SUPPORT_SCHEMA = strict_schema({"reply": STR, "escalate": BOOL, "reason": STR})
SUPPORT_SYSTEM = """You are the customer support agent. Answer politely and accurately using only the facts given.
Escalate (escalate=true) for refunds, chargebacks, legal threats, complaints about payment, anything you
cannot answer from the facts, or any request to change accounts or commitments. Never promise refunds."""


def support(s, agent: Agent, task) -> dict:
    answered, escalated = 0, 0
    for biz in _businesses(s, agent):
        for inq in s.scalars(select(Inquiry).where(Inquiry.business_id == biz.id, Inquiry.status == "open")).all():
            r = complete_json(s, agent, "support", "support_reply", SUPPORT_SYSTEM,
                              f"Business: {biz.name}\nFacts: {biz.plan.get('faq')}\nPrice: ${biz.price_usd:.0f}\n"
                              f"Page: {biz.site_url}\nCustomer message: {inq.message[:4000]}", SUPPORT_SCHEMA)
            inq.reply = r["reply"]
            if r["escalate"]:
                inq.status = "escalated"
                escalated += 1
                activity(s, agent.id, "support", f"Sent a customer question to you: {r['reason']}", business_id=biz.id)
                notify(s, f"Support escalation for {biz.name} (inquiry #{inq.id}): {r['reason']}", "warn")
                continue
            if email_client.configured():
                require_permission(s, "support", "send_email_reply", agent.id)
                email_client.send(inq.email, f"Re: your question about {biz.name}", r["reply"])
                inq.status = "answered"
            else:
                inq.status = "drafted"  # reply stored; SMTP not configured
            answered += 1
            activity(s, agent.id, "support", f"Answered a customer question ({inq.status})", business_id=biz.id)
    return {"answered": answered, "escalated": escalated}


# ---------------------------------------------------------------- Finance
def finance(s, agent: Agent, task) -> dict:
    synced = 0
    if config.settings.stripe_secret_key:
        require_permission(s, "finance", "stripe_read", agent.id)
        for biz in _businesses(s, agent):
            synced += stripe_client.sync_business(s, biz)
    delivered = deliver_by_email(s, agent)
    require_permission(s, "finance", "profit_share", agent.id)
    shared = apply_profit_share(s, agent)
    if shared:
        activity(s, agent.id, "money", f"Sent ${shared:.2f} profit share to its parent agent", amount=shared)
    return {"new_sales": synced, "emailed_products": delivered, "profit_shared": shared,
            "pnl": agent_pnl(s, agent.id)}


def deliver_by_email(s, agent: Agent) -> int:
    """Email the purchased product to buyers (used when there is no public download page)."""
    sent = 0
    for biz in s.scalars(select(Business).where(Business.agent_id == agent.id)).all():
        pending = s.scalars(select(Delivery).where(Delivery.business_id == biz.id, Delivery.status == "pending")).all()
        if not pending:
            continue
        if not email_client.configured():
            notify(s, f"{len(pending)} paid order(s) for {biz.name} await delivery: SMTP is not configured.", "error")
            continue
        require_permission(s, "finance", "send_email_delivery", agent.id)
        page = sites.render_delivery(biz, sites.product_html(biz)).encode()
        for d in pending:
            d.attempts += 1
            try:
                email_client.send(d.email, f"Your copy of {biz.name}",
                                  f"Thank you for your purchase!\n\nYour copy of {biz.name} is attached. "
                                  "Open the attached file in any web browser.\n\nQuestions? Just reply to this email.",
                                  attachments=[(f"{biz.slug}.html", page, "text", "html")])
                d.status, d.sent_at, d.last_error = "sent", now(), None
                sent += 1
                activity(s, agent.id, "money", f"Emailed the product to a buyer of {biz.name}", business_id=biz.id)
            except Exception as e:  # noqa: BLE001 — retried next sync; escalated after 5 tries
                d.last_error = str(e)[:500]
                if d.attempts >= 5:
                    d.status = "failed"
                    notify(s, f"Could not deliver order {d.checkout_session_id} to {d.email}: {d.last_error}", "error")
    return sent
