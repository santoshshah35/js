"""Payment-provider availability for the owner's country.

This system does NOT assume any provider works in a given country. The table
below records what research found (with sources and date) and marks every
entry for Nepal as UNVERIFIED. The launcher therefore asks the owner (via an
Approval) to confirm a provider they have actually opened, verified, and can
withdraw from, before any listing goes live.
"""
from __future__ import annotations

RESEARCHED_ON = "2026-12-18"

PROVIDERS = {
    "gumroad": {
        "type": "merchant of record marketplace",
        "api": "verify products + sales sync (REST v2), Ping webhooks",
        "product_creation_via_api": False,
        "NP": {"status": "unverified",
               "notes": "Gumroad pays out via PayPal/bank in 100+ countries per third-party sources; Nepal not "
                        "confirmed. PayPal personal accounts in Nepal historically cannot receive payments. "
                        "Confirm in Gumroad Settings > Payments before listing.",
               "sources": ["https://gumroad.com/help/article/13-getting-paid"]},
    },
    "lemonsqueezy": {
        "type": "merchant of record (handles sales tax/VAT)",
        "api": "verify products + orders sync (JSON:API), signed webhooks",
        "product_creation_via_api": False,
        "NP": {"status": "unverified",
               "notes": "Bank payouts to 79 countries + PayPal to 200+; Nepal not found in the visible bank list. "
                        "Check the supported-countries page and complete store activation/KYC first.",
               "sources": ["https://docs.lemonsqueezy.com/help/getting-started/supported-countries",
                           "https://docs.lemonsqueezy.com/help/getting-started/getting-paid"]},
    },
    "stripe": {
        "type": "payment processor (you are merchant of record)",
        "api": "full",
        "product_creation_via_api": True,
        "NP": {"status": "likely_unavailable",
               "notes": "Nepal does not appear on Stripe's supported-country list per available sources. Only "
                        "possible via a legal entity in a supported country -- a legal/tax decision for the owner.",
               "sources": ["https://stripe.com/global"]},
    },
    "paddle": {
        "type": "merchant of record (software focus)",
        "api": "full", "product_creation_via_api": True,
        "NP": {"status": "unverified",
               "notes": "Paddle serves most countries except a sanctions list; check whether Nepal is excluded "
                        "and whether payout method works. Not integrated in this MVP.",
               "sources": ["https://www.paddle.com/help/legal/sanctions/which-countries-are-supported-by-paddle"]},
    },
}

INTEGRATED = ("gumroad", "lemonsqueezy")


def for_country(country: str) -> list[dict]:
    out = []
    for name, info in PROVIDERS.items():
        c = info.get(country, {"status": "unverified", "notes": "no research recorded for this country", "sources": []})
        out.append({"provider": name, "integrated": name in INTEGRATED, "type": info["type"],
                    "status": c["status"], "notes": c["notes"], "sources": c["sources"],
                    "researched_on": RESEARCHED_ON})
    return out
