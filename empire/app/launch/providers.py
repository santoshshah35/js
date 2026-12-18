"""Payment-platform adapters (Gumroad, Lemon Squeezy).

Neither platform lets third-party API clients create products or upload files,
so the account owner creates the listing once (an Approval task with exact
copy, price and the delivery file prepared by the agents). Everything after
that is automated: listing verification, sale webhooks, periodic sales sync,
and delivery (handled by the platform on purchase).

Sales are recorded only from (a) signed/secret-verified webhooks or (b) the
platform's own API -- never inferred.
"""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from datetime import datetime

import httpx

from app import config


@dataclass
class ProviderSale:
    provider: str
    external_id: str
    product_id: str
    amount_cents: int
    fee_cents: int
    fee_is_estimate: bool
    currency: str
    refunded: bool
    is_test: bool
    email: str | None
    occurred_at: datetime | None
    raw: dict


class ProviderError(RuntimeError):
    pass


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _fee(amount: int, pct: float, fixed: int) -> int:
    return int(round(amount * pct / 100.0)) + (fixed if amount > 0 else 0)


class Gumroad:
    name = "gumroad"
    base = "https://api.gumroad.com/v2"

    def __init__(self, client: httpx.Client | None = None):
        self.token = config.settings.gumroad_access_token
        self.client = client or httpx.Client(timeout=30)

    def configured(self) -> bool:
        return bool(self.token)

    def verify_product(self, product_id: str) -> dict:
        if not self.token:
            raise ProviderError("GUMROAD_ACCESS_TOKEN not configured")
        r = self.client.get(f"{self.base}/products/{product_id}", params={"access_token": self.token})
        data = r.json()
        if r.status_code != 200 or not data.get("success"):
            raise ProviderError(f"Gumroad product lookup failed: {data.get('message', r.status_code)}")
        p = data["product"]
        return {"name": p.get("name"), "price_cents": p.get("price"), "currency": (p.get("currency") or "usd").upper(),
                "published": bool(p.get("published")), "url": p.get("short_url"), "raw_id": p.get("id")}

    def list_sales(self, product_id: str, after: str | None = None) -> list[ProviderSale]:
        if not self.token:
            raise ProviderError("GUMROAD_ACCESS_TOKEN not configured")
        s = config.settings
        params = {"access_token": self.token, "product_id": product_id}
        if after:
            params["after"] = after
        out, page_key = [], None
        for _ in range(50):
            if page_key:
                params["page_key"] = page_key
            data = self.client.get(f"{self.base}/sales", params=params).json()
            if not data.get("success"):
                raise ProviderError(f"Gumroad sales sync failed: {data.get('message')}")
            for sale in data.get("sales", []):
                amount = int(sale.get("price") or 0)
                fee = sale.get("gumroad_fee")
                out.append(ProviderSale(
                    provider="gumroad", external_id=str(sale["id"]), product_id=str(sale.get("product_id")),
                    amount_cents=amount,
                    fee_cents=int(fee) if fee is not None else _fee(amount, s.gumroad_fee_pct, s.gumroad_fee_fixed_cents),
                    fee_is_estimate=fee is None, currency=(sale.get("currency_symbol") and "USD") or "USD",
                    refunded=bool(sale.get("refunded")), is_test=False, email=sale.get("email"),
                    occurred_at=_parse_dt(sale.get("created_at")), raw={"id": sale["id"]}))
            page_key = data.get("next_page_key")
            if not page_key:
                break
        return out

    @staticmethod
    def parse_ping(form: dict, url_secret: str | None) -> ProviderSale:
        s = config.settings
        if not s.gumroad_ping_secret or not hmac.compare_digest(url_secret or "", s.gumroad_ping_secret):
            raise ProviderError("invalid Gumroad ping secret")
        if s.gumroad_seller_id and form.get("seller_id") != s.gumroad_seller_id:
            raise ProviderError("seller_id mismatch")
        amount = int(form.get("price") or 0)
        return ProviderSale(
            provider="gumroad", external_id=str(form.get("sale_id")), product_id=str(form.get("product_id")),
            amount_cents=amount, fee_cents=_fee(amount, s.gumroad_fee_pct, s.gumroad_fee_fixed_cents),
            fee_is_estimate=True, currency=(form.get("currency") or "usd").upper(),
            refunded=str(form.get("refunded")).lower() == "true", is_test=str(form.get("test")).lower() == "true",
            email=form.get("email"), occurred_at=_parse_dt(form.get("sale_timestamp")),
            raw={k: form.get(k) for k in ("sale_id", "product_id", "price", "test", "refunded")})


class LemonSqueezy:
    name = "lemonsqueezy"
    base = "https://api.lemonsqueezy.com/v1"

    def __init__(self, client: httpx.Client | None = None):
        self.key = config.settings.lemonsqueezy_api_key
        self.client = client or httpx.Client(timeout=30)

    def configured(self) -> bool:
        return bool(self.key)

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.key}", "Accept": "application/vnd.api+json"}

    def verify_product(self, product_id: str) -> dict:
        if not self.key:
            raise ProviderError("LEMONSQUEEZY_API_KEY not configured")
        r = self.client.get(f"{self.base}/products/{product_id}", headers=self._headers())
        if r.status_code != 200:
            raise ProviderError(f"Lemon Squeezy product lookup failed: HTTP {r.status_code}")
        a = r.json()["data"]["attributes"]
        return {"name": a.get("name"), "price_cents": a.get("price"), "currency": "USD",
                "published": a.get("status") == "published", "url": a.get("buy_now_url"),
                "store_id": str(a.get("store_id"))}

    @staticmethod
    def _order_to_sale(order: dict) -> ProviderSale:
        s = config.settings
        a = order["attributes"]
        item = a.get("first_order_item") or {}
        amount = int(a.get("total") or 0)
        return ProviderSale(
            provider="lemonsqueezy", external_id=str(order["id"]), product_id=str(item.get("product_id")),
            amount_cents=amount, fee_cents=_fee(amount, s.lemonsqueezy_fee_pct, s.lemonsqueezy_fee_fixed_cents),
            fee_is_estimate=True, currency=(a.get("currency") or "USD").upper(),
            refunded=bool(a.get("refunded")) or a.get("status") == "refunded", is_test=bool(a.get("test_mode")),
            email=a.get("user_email"), occurred_at=_parse_dt(a.get("created_at")),
            raw={"id": order["id"], "status": a.get("status"), "identifier": a.get("identifier")})

    def list_sales(self, product_id: str, after: str | None = None) -> list[ProviderSale]:
        if not self.key:
            raise ProviderError("LEMONSQUEEZY_API_KEY not configured")
        params = {"page[size]": 100}
        if config.settings.lemonsqueezy_store_id:
            params["filter[store_id]"] = config.settings.lemonsqueezy_store_id
        url, out = f"{self.base}/orders", []
        for _ in range(50):
            r = self.client.get(url, headers=self._headers(), params=params)
            if r.status_code != 200:
                raise ProviderError(f"Lemon Squeezy orders sync failed: HTTP {r.status_code}")
            body = r.json()
            for order in body.get("data", []):
                sale = self._order_to_sale(order)
                if sale.product_id == str(product_id):
                    out.append(sale)
            url = (body.get("links") or {}).get("next")
            params = None
            if not url:
                break
        return out

    @staticmethod
    def verify_signature(raw_body: bytes, signature: str | None) -> bool:
        secret = config.settings.lemonsqueezy_webhook_secret
        if not secret or not signature:
            return False
        digest = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(digest, signature)

    @classmethod
    def parse_webhook(cls, payload: dict) -> tuple[str, ProviderSale | None]:
        event = (payload.get("meta") or {}).get("event_name", "")
        data = payload.get("data") or {}
        if event in ("order_created", "order_refunded") and data.get("type") == "orders":
            return event, cls._order_to_sale(data)
        return event, None


def get(name: str, client: httpx.Client | None = None):
    return {"gumroad": Gumroad, "lemonsqueezy": LemonSqueezy}[name](client)


PROVIDERS_INTEGRATED = ("gumroad", "lemonsqueezy")
