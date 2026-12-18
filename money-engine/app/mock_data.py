"""DEVELOPMENT / TEST ONLY canned LLM responses. Anything produced from these is
stored with simulated=True and labelled SIMULATED in the dashboard. The mock
provider refuses to run when MODE=production."""
from __future__ import annotations

import hashlib

_OPPS = [
    ("Freelance Proposal Template Kit", "digital_product", "freelance web designers writing client proposals",
     "Proposal, scope and follow-up templates with fill-in guidance.", 19, True, 2),
    ("Etsy Shop Launch Checklist", "digital_product", "first-time Etsy sellers of handmade goods",
     "A step-by-step launch checklist and listing-writing worksheet.", 12, True, 3),
    ("Local Bakery Website Service", "website_services", "independent bakeries without websites",
     "Done-for-you one-page website with menu and ordering link.", 300, False, 5),
    ("Remote Team Meeting Playbook", "digital_product", "managers of small remote teams",
     "Meeting agendas, async update templates and facilitation scripts.", 24, True, 2),
    ("AI Invoice Reminder SaaS", "ai_saas", "solo consultants with late-paying clients",
     "Polite automated reminder sequences connected to invoices.", 9, False, 6),
    ("Podcast Guest Outreach Kit", "digital_product", "new podcasters booking their first guests",
     "Guest research worksheet, pitch templates, prep questionnaire.", 17, True, 3),
]


def _pick(prompt: str, n: int) -> int:
    return int(hashlib.sha256(prompt.encode()).hexdigest(), 16) % n


def respond(purpose: str, prompt: str) -> dict:
    if purpose == "opportunities":
        start = _pick(prompt, len(_OPPS))
        out = []
        for i in range(6):
            t, cat, niche, offer, price, auto, risk = _OPPS[(start + i) % len(_OPPS)]
            out.append({"title": t, "category": cat, "niche": niche, "description": f"[SIMULATED] {offer}",
                        "offer": offer, "price_usd": price, "target_customer": niche,
                        "acquisition_channels": ["SEO articles", "community answers"],
                        "startup_cost_usd": 0 if auto else 50, "fully_automatable": auto,
                        "scores": {"market_demand": 6 + i % 3, "competition": 5, "startup_cost": 1 if auto else 5,
                                   "time_to_revenue": 3, "profit_potential": 6, "automation_potential": 9 if auto else 3,
                                   "customer_acquisition_cost": 5, "risk": risk, "scalability": 6}})
        return {"opportunities": out}
    if purpose == "business_plan":
        name = "Simulated " + prompt.split("\n")[0].replace("Opportunity: ", "")[:60]
        return {"brand_name": name, "tagline": "[SIMULATED] A practical kit that saves you hours.",
                "headline": f"{name}", "subheadline": "[SIMULATED dev-mode content — not a real offer]",
                "cta": "Get the kit", "seo_title": name, "meta_description": "Simulated development content.",
                "keywords": ["simulated keyword one", "simulated keyword two"],
                "benefits": ["Save time", "Look professional", "Use immediately"],
                "faq": [{"q": "How is it delivered?", "a": "Instantly on the page after payment."}],
                "product_outline": [{"heading": "Getting started", "summary": "Overview"},
                                    {"heading": "Templates", "summary": "The templates"}],
                "target_customer": "simulated customer", "positioning_vs_competitors": "simulated",
                "marketing_plan": ["SEO articles"], "success_metrics": ["first sale"]}
    if purpose == "product":
        return {"title": "[SIMULATED] Product", "sections": [
            {"heading": "Getting started", "paragraphs": ["Simulated content."], "bullets": ["Step 1", "Step 2"]}]}
    if purpose == "article":
        n = _pick(prompt, 10_000)
        return {"title": f"[SIMULATED] Guide {n}", "target_keyword": "simulated",
                "sections": [{"heading": "Intro", "paragraphs": ["Simulated article."], "bullets": []}]}
    if purpose == "support_reply":
        esc = "refund" in prompt.lower()
        return {"reply": "[SIMULATED] Thanks for reaching out — delivery is instant after payment.",
                "escalate": esc, "reason": "refund request" if esc else ""}
    raise ValueError(f"no mock for purpose {purpose}")
