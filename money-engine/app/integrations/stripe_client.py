"""Stripe integration (REST over HTTPS). Requires STRIPE_SECRET_KEY.

Revenue enters the ledger ONLY from completed, paid Checkout Sessions fetched from
Stripe (webhook or polling sync) — never from model output.
"""
from __future__ import annotations

import hashlib
import hmac
import time

import httpx
from sqlalchemy import select

from app import config
from app.core import activity
from app.finance import record
from app.models import Business, Delivery, Lead

API = "https://api.stripe.com/v1"


class StripeNotConfigured(Exception):
    pass


def _key() -> str:
    k = config.settings.stripe_secret_key
    if not k:
        raise StripeNotConfigured("STRIPE_SECRET_KEY is not set")
    return k


def _req(method: str, path: str, data: dict | list | None = None, params=None) -> dict:
    r = httpx.request(method, API + path, data=data, params=params, auth=(_key(), ""), timeout=30)
    if r.status_code >= 400:
        raise RuntimeError(f"Stripe {method} {path} failed: {r.status_code} {r.text[:300]}")
    return r.json()


def delivery_mode() -> str | None:
    """How a buyer receives the product after paying:
    "page"  – Stripe redirects to this server's /s/<slug>/thanks page (needs a public PUBLIC_BASE_URL,
              or local hosting where the server is the site);
    "email" – Stripe shows a confirmation and the worker emails the product (needs SMTP);
    None    – no way to deliver, so the business must not take payments."""
    st = config.settings
    if st.api_is_public or (st.site_host == "local" and not st.is_production):
        return "page"
    if st.smtp_host and st.smtp_from:
        return "email"
    return None


def create_payment_link(business: Business) -> dict:
    mode = delivery_mode()
    if mode is None:
        raise RuntimeError("no product delivery path: make PUBLIC_BASE_URL public (https) or configure SMTP")
    product = _req("POST", "/products", {
        "name": business.name[:250],
        "description": (business.plan.get("tagline") or business.niche)[:500],
        "metadata[business_id]": str(business.id),
    })
    price = _req("POST", "/prices", {
        "product": product["id"],
        "unit_amount": str(int(round(business.price_usd * 100))),
        "currency": "usd",
    })
    data = {
        "line_items[0][price]": price["id"],
        "line_items[0][quantity]": "1",
        "metadata[business_id]": str(business.id),
    }
    if mode == "page":
        thanks = f"{config.settings.public_base_url.rstrip('/')}/s/{business.slug}/thanks"
        data |= {"after_completion[type]": "redirect",
                 "after_completion[redirect][url]": thanks + "?session_id={CHECKOUT_SESSION_ID}"}
    else:
        data |= {"after_completion[type]": "hosted_confirmation",
                 "after_completion[hosted_confirmation][custom_message]":
                     f"Thank you! Your copy of {business.name[:80]} is being emailed to you now. "
                     "If it hasn't arrived in 30 minutes, check spam or reply to the receipt email."}
    link = _req("POST", "/payment_links", data)
    return {"product_id": product["id"], "price_id": price["id"], "link_id": link["id"], "url": link["url"],
            "delivery": mode}


def retrieve_session(session_id: str) -> dict:
    return _req("GET", f"/checkout/sessions/{session_id}",
                params=[("expand[]", "payment_intent.latest_charge.balance_transaction")])


def list_paid_sessions(payment_link_id: str, limit: int = 100) -> list[dict]:
    body = _req("GET", "/checkout/sessions", params=[
        ("payment_link", payment_link_id), ("status", "complete"), ("limit", str(limit)),
        ("expand[]", "data.payment_intent.latest_charge.balance_transaction"),
    ])
    return [x for x in body.get("data", []) if x.get("payment_status") == "paid"]


def record_session(s, business: Business, sess: dict) -> bool:
    """Record a paid Checkout Session as revenue (+ Stripe fee expense). Idempotent."""
    if sess.get("payment_status") != "paid" or sess.get("payment_link") != business.payment_link_id:
        return False
    amount = (sess.get("amount_total") or 0) / 100
    pi = sess.get("payment_intent")
    pi_id = pi.get("id") if isinstance(pi, dict) else pi
    tx = record(s, agent_id=business.agent_id, business_id=business.id, kind="revenue", category="sale",
                amount=amount, source="stripe", external_id=sess["id"],
                description=f"Stripe checkout {sess['id']} pi={pi_id} ({sess.get('currency', 'usd')})")
    if tx is None:
        return False
    try:
        bt = sess["payment_intent"]["latest_charge"]["balance_transaction"]
        fee = (bt.get("fee") or 0) / 100
    except (TypeError, KeyError):
        fee = 0
    if fee:
        record(s, agent_id=business.agent_id, business_id=business.id, kind="expense", category="payment_fees",
               amount=fee, source="stripe", external_id=f"fee-{sess['id']}", description="Stripe processing fee")
    email = (sess.get("customer_details") or {}).get("email")
    if email and business.launch_steps.get("delivery") == "email" and \
            not s.scalar(select(Delivery).where(Delivery.checkout_session_id == sess["id"])):
        s.add(Delivery(business_id=business.id, checkout_session_id=sess["id"], email=email))
    if email and not s.scalar(select(Lead).where(Lead.business_id == business.id, Lead.email == email)):
        s.add(Lead(business_id=business.id, email=email, source="checkout", consent=False, stage="won"))
    activity(s, business.agent_id, "money", f"Sale: ${amount:.2f} for {business.name} (paid via Stripe)",
             business_id=business.id, amount=amount)
    return True


def sync_business(s, business: Business) -> int:
    if not business.payment_link_id:
        return 0
    return sum(record_session(s, business, x) for x in list_paid_sessions(business.payment_link_id))


def verify_webhook(payload: bytes, sig_header: str, secret: str, tolerance: int = 300) -> bool:
    """Verify a Stripe-Signature header (t=...,v1=...) per Stripe's scheme."""
    try:
        parts = dict(p.split("=", 1) for p in sig_header.split(",") if "=" in p)
        ts = int(parts["t"])
    except (KeyError, ValueError):
        return False
    sigs = [v for k, v in (p.split("=", 1) for p in sig_header.split(",") if "=" in p) if k == "v1"]
    if abs(time.time() - ts) > tolerance:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sg) for sg in sigs)
