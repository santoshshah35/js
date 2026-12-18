"""Test doubles. Used ONLY by the test-suite; production code never imports this."""
from __future__ import annotations

import json
import re
import time

import httpx

WORDS = ("plan track invoice client budget weekly review export category total margin schedule reminder "
         "checklist template column formula monthly summary goal priority status deadline owner note record "
         "expense income tax estimate report dashboard filter sort project task habit routine").split()


def prose(n_words: int, seed: int = 0) -> str:
    out, sentences = [], []
    for i in range(n_words):
        out.append(WORDS[(i * 7 + seed) % len(WORDS)])
        if len(out) == 12:
            sentences.append(" ".join(out).capitalize() + ".")
            out = []
    return " ".join(sentences)


class FakeLLM:
    def __init__(self, kinds=("spreadsheet_template", "guide")):
        self.kinds = kinds
        self.calls: list[str] = []

    def call(self, *, system, prompt, max_tokens, schema, web_search):
        req = set((schema or {}).get("required", []))
        text, sources = self._route(prompt, req, web_search)
        self.calls.append(next(iter(sorted(req)), "web_search" if web_search else "text"))
        return {"text": text if isinstance(text, str) else json.dumps(text), "input_tokens": len(prompt) // 4,
                "output_tokens": 400, "web_searches": 2 if web_search else 0, "sources": sources,
                "stop_reason": "end_turn", "model": "fake"}

    def _route(self, prompt, req, web_search):
        if web_search:
            return {"competitors": [
                {"name": "Etsy Freelance Tracker", "url": "https://www.etsy.com/listing/1", "price": "$12",
                 "weakness": "no tax estimate"},
                {"name": "Invented Co", "url": "https://hallucinated.example/x", "price": "$9", "weakness": "n/a"},
            ]}, [{"url": "https://www.etsy.com/listing/1", "title": "Etsy listing"}]
        if "queries" in req:
            return {"queries": ["freelance invoice tracker spreadsheet", "track client payments template"],
                    "stack_sites": ["freelancing"], "rationale": "freelancers complain about tracking"}, []
        if "opportunities" in req:
            ids = re.findall(r"\[(ev_[0-9a-f]+)\]", prompt)
            base = {"audience": "freelance designers and developers", "problem": "tracking unpaid invoices "
                    "and estimating quarterly tax by hand is tedious", "evidence_summary": "Many posts ask for "
                    "an invoice tracker template", "price_usd": 19, "revenue_model": "one-time purchase",
                    "acquisition": "SEO for 'freelance invoice tracker', r/freelance answers", "dev_cost_usd": 3,
                    "time_to_launch_days": 1, "risks": "many free templates exist", "advantage": "tax estimate built in",
                    "next_action": "build", "keywords": ["freelance invoice tracker", "client payment template"]}
            return {"opportunities": [
                {**base, "title": "Freelance Invoice & Tax Tracker", "product_kind": self.kinds[0],
                 "concept": "Excel workbook tracking invoices, payments and tax set-aside", "evidence_ids": ids[:9]},
                {**base, "title": "Freelancer Cash-Flow Handbook", "product_kind": self.kinds[1],
                 "concept": "Practical guide to getting paid on time", "evidence_ids": ids[2:7]},
                {**base, "title": "Shipped Planner Box", "product_kind": "guide",
                 "concept": "Physical planner with shipping worldwide", "evidence_ids": ids[:4]},
            ]}, []
        if "brand_name" in req:
            return {"brand_name": "LedgerLeaf", "tagline": "Know who owes you, always", "product_name":
                    "Freelance Invoice Tracker", "color_primary": "#1f4e79", "color_accent": "#f2a541",
                    "voice": "calm and practical"}, []
        if "sheets" in req:
            return {"title": "Freelance Invoice Tracker", "instructions": [prose(15, i) for i in range(6)],
                    "sheets": [{"name": "Invoices", "purpose": "log invoices", "data_rows": 100,
                                "columns": [
                                    {"header": "Client", "width": 20, "formula": "", "format": "text"},
                                    {"header": "Hours", "width": 10, "formula": "", "format": "number"},
                                    {"header": "Rate", "width": 10, "formula": "", "format": "currency"},
                                    {"header": "Amount", "width": 12, "formula": "=B2*C2", "format": "currency"},
                                    {"header": "Tax set-aside", "width": 14, "formula": "=D2*0.25", "format": "currency"}],
                                "example_rows": [["Acme", "10", "50", "", ""], ["Globex", "4", "80", "", ""]],
                                "summary": [{"label": "Total billed", "formula": "=SUM(D2:D101)"}]}]}, []
        if "chapters" in req:
            return {"title": "Get Paid On Time", "subtitle": "A freelancer's handbook",
                    "chapters": [{"title": f"Chapter {i}", "goal": "learn", "key_points": ["a", "b"]} for i in range(1, 7)]}, []
        if "html" in req:
            return {"title": "Rate Calculator", "usage_notes": ["Enter hours"], "html":
                    "<!DOCTYPE html><html><head><title>Rate</title></head><body><h1>Freelance rate calculator</h1>"
                    "<p>Enter your target income and billable hours to see the hourly rate you need to charge.</p>"
                    "<label>Income <input id='i' type='number' value='50000'></label>"
                    "<label>Hours <input id='h' type='number' value='1000'></label><p id='o'></p>"
                    "<script>function u(){document.getElementById('o').textContent=(i.value/h.value).toFixed(2)}"
                    "i.oninput=h.oninput=u;u();</script></body></html>"}, []
        if "accuracy" in req:
            return {"accuracy": 8, "usefulness": 8, "originality": 7, "completeness": 8, "clarity": 9,
                    "issues": [], "verdict": "ship it"}, []
        if "headline_a" in req:
            return {"headline_a": "Stop chasing unpaid invoices", "headline_b": "Know your tax bill before it lands",
                    "subheadline": "A ready-made Excel tracker for freelancers", "benefits": ["See who owes you"],
                    "whats_inside": ["Invoice log with formulas"], "who_for": ["Freelancers"],
                    "not_for": ["Agencies with 50+ clients"], "faq": [{"q": "Excel only?", "a": "Works in Excel and LibreOffice"}],
                    "cta": "Get the tracker", "listing_description": "Excel invoice tracker. Trusted by 10,000 users.",
                    "seo_title": "Freelance Invoice Tracker", "seo_description": "Track invoices"}, []
        if "markdown" in req:
            return {"title": "How to track freelance invoices", "markdown": "# How to track freelance invoices\n\n"
                    + prose(900)}, []
        if "posts" in req:
            return {"posts": [{"channel": "reddit", "text": prose(40), "where": "r/freelance weekly thread"}]}, []
        # free-text chapter
        return "## Chapter\n\n### Steps\n\n" + prose(950, len(prompt) % 13), []


def source_transport() -> httpx.MockTransport:
    now = int(time.time()) - 86400

    def handler(request: httpx.Request) -> httpx.Response:
        host, q = request.url.host, request.url.params.get("q") or request.url.params.get("query") or ""
        if host == "www.reddit.com":
            return httpx.Response(200, json={"data": {"children": [{"data": {
                "permalink": f"/r/freelance/comments/{abs(hash(q)) % 10**6}{i}/x/", "title": f"Is there a template to track invoices? {q} {i}",
                "selftext": "I'm frustrated tracking client payments manually in a spreadsheet; would pay for something good",
                "score": 40 + i, "num_comments": 12, "created_utc": now}} for i in range(8)]}})
        if host == "hn.algolia.com":
            return httpx.Response(200, json={"hits": [{"objectID": f"{abs(hash(q)) % 10**6}{i}", "title": f"Ask HN: {q} {i}",
                                                       "comment_text": "Looking for a simple invoice tracker for my freelance business",
                                                       "points": 15, "num_comments": 4, "created_at_i": now} for i in range(4)]})
        if host == "suggestqueries.google.com":
            return httpx.Response(200, json=[q, [f"{q} free", f"{q} excel", f"{q} for freelancers"]])
        if host == "api.stackexchange.com":
            return httpx.Response(429, json={"error": "throttled"})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def lemonsqueezy_transport(published=True) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/products/"):
            return httpx.Response(200, json={"data": {"id": "123", "attributes": {
                "name": "Freelance Invoice Tracker", "price": 1900, "status": "published" if published else "draft",
                "buy_now_url": "https://ledgerleaf.lemonsqueezy.com/buy/abc", "store_id": 1}}})
        if request.url.path == "/v1/orders":
            return httpx.Response(200, json={"data": [], "links": {}})
        return httpx.Response(404)

    return httpx.MockTransport(handler)
