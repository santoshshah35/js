"""End-to-end: research -> build -> QA -> launch -> sale -> profit -> spawn.

The model and external HTTP are replaced by deterministic fakes, and the sale is
a signed webhook delivered by the test itself. This verifies the pipeline's
logic; it is not evidence of real-world revenue.
"""
import hashlib
import hmac
import json
from datetime import timedelta

import httpx
from fastapi.testclient import TestClient

from tests.fakes import FakeLLM, lemonsqueezy_transport, source_transport

AUTH = ("owner", "test-pass")


def _ls_order(order_id, total, product_id="123", test_mode=False, event="order_created"):
    return {"meta": {"event_name": event}, "data": {"type": "orders", "id": order_id, "attributes": {
        "identifier": f"id-{order_id}", "total": total, "currency": "USD", "status": "paid", "refunded": False,
        "test_mode": test_mode, "user_email": "buyer@example.com", "created_at": "2026-12-18T10:00:00Z",
        "first_order_item": {"product_id": int(product_id)}}}}


def _post_signed(client, payload, secret="whsec"):
    raw = json.dumps(payload).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return client.post("/webhooks/lemonsqueezy", content=raw,
                       headers={"x-signature": sig, "content-type": "application/json"})


def test_full_business_lifecycle(env):
    from app import db, llm
    from app.api.main import app
    from app.models import Agent, Business, CapitalGrant, Expense, Memory, Opportunity, Product, Sale, Task, utcnow
    from app.orchestrator import Context, tick
    from app.policy import set_policy
    from app.research.sources import Sources

    fake = FakeLLM()
    llm.set_backend(fake)
    ctx = Context(sources=Sources(httpx.Client(transport=source_transport()), min_interval=0),
                  http_client=httpx.Client(transport=lemonsqueezy_transport()))

    with db.session_scope() as s:
        set_policy(s, {"auto_start_first_business": True, "seed_budget_usd": 15.0, "child_budget_usd": 10.0,
                       "min_net_profit_to_expand_usd": 20.0})

    # --- autonomous stages until it needs the owner -------------------------------
    for _ in range(8):
        with db.session_scope() as s:
            tick(s, ctx)
            biz = s.query(Business).first()
            if biz.stage == "awaiting_listing":
                break
    with db.session_scope() as s:
        biz = s.query(Business).one()
        assert biz.stage == "awaiting_listing", biz.stage
        opps = s.query(Opportunity).all()
        assert len(opps) == 3
        physical = next(o for o in opps if "Shipped" in o.title)
        assert physical.status == "rejected" and "physical" in physical.rejection_reason
        sel = s.get(Opportunity, biz.opportunity_id)
        assert sel.product_kind == "spreadsheet_template"
        # hallucinated competitor URL was dropped, real one kept
        assert [c["name"] for c in sel.competitors] == ["Etsy Freelance Tracker"]
        product = s.query(Product).one()
        assert product.status == "ready" and product.qa_report["passed"]
        assert product.bundle_path.endswith(".zip")
        assert "Trusted by" not in biz.site["copy"]["listing_description"]  # unverifiable claim removed
        api_cost = sum(e.amount_usd for e in s.query(Expense).filter(Expense.category == "api"))
        assert api_cost > 0
        bid, slug = biz.id, biz.slug

    client = TestClient(app)
    assert client.get("/").status_code == 401
    assert client.get("/", auth=AUTH).status_code == 200
    r = client.get("/approvals", auth=AUTH)
    assert "Create the storefront listing" in r.text

    # landing page exists before launch, without a buy button
    page = client.get(f"/s/{slug}/")
    assert page.status_code == 200 and "Launching soon" in page.text

    # --- owner creates the listing and reports it -----------------------------------
    with db.session_scope() as s:
        from app.models import Approval
        apid = s.query(Approval).one().id
    r = client.post(f"/actions/approval/{apid}", auth=AUTH, data={
        "decision": "approve", "provider": "lemonsqueezy", "product_id": "123",
        "checkout_url": "https://ledgerleaf.lemonsqueezy.com/buy/abc"}, follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        tick(s, ctx)
        biz = s.get(Business, bid)
        assert biz.stage == "live"

    page = client.get(f"/s/{slug}/", headers={"user-agent": "Mozilla/5.0"})
    assert "/go/" in page.text
    go = client.get(f"/go/{bid}?v=a", headers={"user-agent": "Mozilla/5.0"}, follow_redirects=False)
    assert go.status_code == 302 and "lemonsqueezy.com" in go.headers["location"]
    assert client.get(f"/s/{slug}/privacy").status_code == 200
    assert client.get(f"/s/{slug}/sitemap.xml").status_code == 200

    # --- sales via signed webhooks ----------------------------------------------------
    assert _post_signed(client, _ls_order("900", 4900), secret="wrong").status_code == 403
    assert _post_signed(client, _ls_order("901", 4900, test_mode=True)).status_code == 200
    assert _post_signed(client, _ls_order("902", 4900)).status_code == 200
    assert _post_signed(client, _ls_order("902", 4900)).status_code == 200  # duplicate delivery is idempotent

    from app.finance.ledger import allocation
    with db.session_scope() as s:
        assert s.query(Sale).count() == 2
        a = allocation(s, bid)
        assert a["sales_count"] == 1                      # test-mode sale excluded
        assert a["gross_revenue_usd"] == 49.0
        assert 40 < a["net_profit_usd"] < 49              # minus fees and metered API costs
        assert abs(a["reinvest_total_usd"] - a["net_profit_usd"] * 0.5) < 0.02

    # --- manager review triggers expansion ----------------------------------------
    with db.session_scope() as s:
        for t in s.query(Task).filter(Task.business_id == bid, Task.status == "pending"):
            t.run_after = utcnow() - timedelta(minutes=1)
    with db.session_scope() as s:
        tick(s, ctx)
    with db.session_scope() as s:
        children = s.query(Business).filter(Business.parent_business_id == bid).all()
        assert len(children) == 1
        child = children[0]
        child_agent = s.get(Agent, child.agent_id)
        assert child_agent.generation == 2 and child.budget_limit_usd == 10.0
        assert child.funded_from == "reinvestment"
        assert s.query(CapitalGrant).one().amount_usd == 10.0
        assert s.query(Memory).filter(Memory.agent_id == child_agent.id, Memory.inherited_from.isnot(None)).count() > 0
        roles = {a.role for a in s.query(Agent).filter(Agent.parent_id == child_agent.id)}
        assert roles == {"product", "growth", "sales", "manager"}
        a = allocation(s, bid)
        assert a["reinvest_available_usd"] == round(a["reinvest_total_usd"] - 10.0, 2)

    # second review must not spawn again (child still pre-launch; pool now below budget)
    from app.factory.spawner import expansion_check
    with db.session_scope() as s:
        ok, reasons, _ = expansion_check(s, s.get(Business, bid))
        assert not ok and any("pre-launch" in r for r in reasons)

    from app.models import ContentPiece
    with db.session_scope() as s:
        art = s.query(ContentPiece).filter(ContentPiece.business_id == bid, ContentPiece.kind == "article").one()
        assert art.status == "published"
        assert s.query(ContentPiece).filter(ContentPiece.status == "needs_approval").count() >= 1
        art_slug = art.slug
    assert client.get(f"/s/{slug}/blog/{art_slug}").status_code == 200
    assert client.get(f"/businesses/{bid}", auth=AUTH).status_code == 200
    for p in ("/agents", "/research", "/settings", "/events"):
        assert client.get(p, auth=AUTH).status_code == 200, p

    r = client.get("/api/summary", auth=AUTH)
    assert r.json()["counts"]["spawns"] == 2

    # --- GitHub Pages export ------------------------------------------------------
    from app.export import export_static
    out = env / "_site"
    with db.session_scope() as s:
        assert export_static(s, out, "https://user.github.io/js") == [slug]
    landing = (out / slug / "index.html").read_text()
    assert "https://ledgerleaf.lemonsqueezy.com/buy/abc" in landing       # direct checkout link
    assert "sendBeacon" not in landing and "/lead/" not in landing     # no server-only features
    assert f'href="/js/{slug}/privacy/"' in landing
    assert (out / slug / "blog" / art_slug / "index.html").exists()
    assert (out / slug / "refunds" / "index.html").exists()
    assert "https://user.github.io/js/" in (out / slug / "sitemap.xml").read_text()
    exported = "".join(f.read_text(errors="ignore") for f in out.rglob("*") if f.is_file())
    assert "buyer@example.com" not in exported and "net_profit" not in exported and ".zip" not in exported

    # --- ephemeral disk: product files come back from the database -------------------
    import shutil
    from pathlib import Path
    from app.products.builder import restore_files
    with db.session_scope() as s:
        p = s.query(Product).filter(Product.business_id == bid).one()
        shutil.rmtree(Path(p.files[0]).parent.parent)
        assert not Path(p.files[0]).exists()
        restore_files(p)
        assert all(Path(f).exists() for f in p.files) and Path(p.bundle_path).exists()
        pid = p.id
    dl = client.get(f"/download/product/{pid}", auth=AUTH)
    assert dl.status_code == 200 and dl.content[:2] == b"PK"
