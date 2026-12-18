"""Business launcher: brand site, sales copy, legal pages, storefront handoff.

The landing page is rendered by the API at /s/{slug}/ so the sales agent can
run headline A/B tests and the analytics endpoint sees every view and
checkout click. Sales copy is checked for unverifiable claims before use.
"""
from __future__ import annotations

import re
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.orm import Session

from app import config, llm, ops
from app.launch import eligibility
from app.models import Agent, Approval, Business, ContentPiece, Opportunity, Product
from app.products.builder import slugify

TEMPLATES = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"),
                        autoescape=select_autoescape(["html"]))

# Claims we cannot substantiate are not allowed in sales copy.
BANNED_CLAIMS = re.compile(r"(guarantee[ds]? (results|income|success)|\b\d{2,}[,\d]* (happy )?(customers|users|buyers)\b|"
                           r"#1 |best[- ]selling|as seen on|trusted by \d|\b\d+(\.\d+)? ?(stars|★)|testimonial|"
                           r"make \$\d|earn \$\d|overnight)", re.I)

COPY_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["headline_a", "headline_b", "subheadline", "benefits", "whats_inside", "who_for",
                 "not_for", "faq", "cta", "listing_description", "seo_title", "seo_description"],
    "properties": {
        "headline_a": {"type": "string"}, "headline_b": {"type": "string"}, "subheadline": {"type": "string"},
        "benefits": {"type": "array", "items": {"type": "string"}},
        "whats_inside": {"type": "array", "items": {"type": "string"}},
        "who_for": {"type": "array", "items": {"type": "string"}},
        "not_for": {"type": "array", "items": {"type": "string"}},
        "faq": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                           "required": ["q", "a"],
                                           "properties": {"q": {"type": "string"}, "a": {"type": "string"}}}},
        "cta": {"type": "string"}, "listing_description": {"type": "string"},
        "seo_title": {"type": "string"}, "seo_description": {"type": "string"},
    },
}


def _strip_banned(obj):
    if isinstance(obj, str):
        return BANNED_CLAIMS.sub("", obj).strip()
    if isinstance(obj, list):
        return [_strip_banned(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _strip_banned(v) for k, v in obj.items()}
    return obj


def write_copy(db: Session, agent: Agent, business: Business, opp: Opportunity, product: Product) -> dict:
    inside = product.spec.get("outline", {}).get("chapters") or product.spec.get("sheet_spec", {}).get("sheets") \
        or product.spec.get("usage_notes")
    prompt = (f"Write truthful sales copy for '{product.name}' ({product.kind}) by {business.brand['brand_name']}.\n"
              f"Audience: {opp.audience}\nProblem: {opp.problem}\nWhat the product actually contains: {inside}\n"
              f"Price: ${opp.price_usd:.0f} one-time.\nVoice: {business.brand.get('voice')}\n"
              "Rules: describe only what is really in the product; no testimonials, ratings, customer counts, "
              "income claims or guarantees of results; include who it is NOT for. Two different headline "
              "angles for an A/B test. listing_description is plain text for the marketplace listing.")
    data = llm.call(db, agent, business=business, purpose="launch:copy", system="You write honest, clear, "
                    "conversion-focused copy that complies with consumer-protection rules.",
                    prompt=prompt, schema=COPY_SCHEMA, max_tokens=4000)["data"]
    return _strip_banned(data)


def prepare(db: Session, agent: Agent, business: Business, opp: Opportunity, product: Product) -> Approval:
    """Generate the site and ask the owner to create the storefront listing."""
    if not business.slug:
        base, n = slugify(business.brand["brand_name"]), 1
        slug = base
        while db.query(Business).filter(Business.slug == slug, Business.id != business.id).first():
            n += 1
            slug = f"{base}-{n}"
        business.slug = slug
    copy = write_copy(db, agent, business, opp, product)
    price = max(1.0, round(opp.price_usd))
    business.site = {"copy": copy, "price_usd": price, "checkout_url": None,
                     "preview": _preview(product), "variants": ["a", "b"], "winner": None}
    approval = Approval(
        business_id=business.id, agent_id=agent.id, kind="create_listing",
        title=f"Create the storefront listing for '{product.name}'",
        details={
            "why_owner": "Payment platforms do not allow API clients to create products or receive payouts on "
                         "your behalf; the account (and its KYC/payouts) must be yours.",
            "provider_eligibility": eligibility.for_country(config.settings.owner_country),
            "steps": [
                "Pick a provider you have personally verified can pay out to you (see eligibility notes).",
                f"Create a digital product named '{product.name}' priced ${price:.0f} USD.",
                f"Upload the delivery file: {product.bundle_path}",
                "Paste the listing description below.",
                "Publish it, then submit the provider, product ID and checkout URL here.",
                (f"Gumroad: set Settings > Advanced > Ping URL to {config.settings.public_base_url}/webhooks/gumroad/<GUMROAD_PING_SECRET>. "
                 f"Lemon Squeezy: add a webhook to {config.settings.public_base_url}/webhooks/lemonsqueezy for order_created and order_refunded.")
                if config.settings.webhooks_enabled else
                "No webhook needed: sales are pulled from the provider's API every hour (make sure its API key is set).",
            ],
            "product_name": product.name, "price_usd": price, "delivery_file": product.bundle_path,
            "listing_description": copy["listing_description"],
        })
    db.add(approval)
    ops.record(db, "launch.listing_requested", f"Owner action needed: create listing for {product.name}",
               agent_id=agent.id, business_id=business.id, notify=True)
    return approval


def _preview(product: Product) -> str:
    if product.kind == "guide":
        md = next((f for f in product.files if f.endswith(".md")), None)
        if md and Path(md).exists():
            words = Path(md).read_text(encoding="utf-8").split()
            return " ".join(words[:220]) + " ..."
    return ""


def render_landing(business: Business, variant: str, articles: list[ContentPiece], *,
                   static: bool = False, base: str | None = None) -> str:
    return TEMPLATES.get_template("landing.html").render(
        b=business, copy=business.site["copy"], headline=business.site["copy"][f"headline_{variant}"],
        variant=variant, price=business.site["price_usd"], has_checkout=bool(business.site.get("checkout_url")),
        articles=articles, base=base if base is not None else f"/s/{business.slug}", static=static)


def render_page(business: Business, name: str, *, static: bool = False, base: str | None = None, **extra) -> str:
    return TEMPLATES.get_template(f"{name}.html").render(
        b=business, base=base if base is not None else f"/s/{business.slug}",
        copy=business.site.get("copy", {}), static=static, **extra)
