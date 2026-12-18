"""Cloudflare Pages hosting, static-site rendering and email delivery (no network: calls are stubbed)."""
import os
import subprocess
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import config
from app.agents import factory
from app.agents.operations import deliver_by_email
from app.db import session_scope
from app.integrations import email_client, hosting, stripe_client
from app.models import Business, ContentPiece, Delivery


@pytest.fixture
def cloudflare(monkeypatch):
    monkeypatch.setenv("SITE_HOST", "cloudflare_pages")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "cf-test")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acc123")
    config.reload_settings()
    calls = {"http": [], "deploy": []}
    projects = {}

    def fake_request(method, url, headers=None, json=None, timeout=None):
        calls["http"].append((method, url, json))
        assert headers["Authorization"] == "Bearer cf-test" and "/accounts/acc123/pages/projects" in url
        name = url.rsplit("/", 1)[-1]
        if method == "GET":
            if name not in projects:
                return SimpleNamespace(status_code=404, headers={"content-type": "application/json"}, text="",
                                       json=lambda: {"success": False, "errors": [{"code": 8000007}]})
            res = projects[name]
        else:
            res = projects.setdefault(json["name"], {"subdomain": f"{json['name']}.pages.dev"})
        return SimpleNamespace(status_code=200, headers={"content-type": "application/json"}, text="",
                               json=lambda: {"success": True, "result": res})

    def fake_run(cmd, env=None, **kw):
        calls["deploy"].append((cmd, env["CLOUDFLARE_API_TOKEN"], env["CLOUDFLARE_ACCOUNT_ID"]))
        assert os.path.isfile(os.path.join(cmd[cmd.index("deploy") + 1], "index.html"))
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(hosting.httpx, "request", fake_request)
    monkeypatch.setattr(hosting.subprocess, "run", fake_run)
    return calls


def _biz(s, **kw):
    a = factory.create_agent(s, name="r", budget=10)
    b = Business(agent_id=a.id, name="Kit Co", slug="kit-co", niche="n", category="digital_product", price_usd=19,
                 plan={"headline": "H", "benefits": ["b"], "faq": [{"q": "q", "a": "a"}], "cta": "Buy"}, **kw)
    s.add(b)
    s.flush()
    return b


def test_project_name_rules():
    assert hosting.project_name("My_Kit!!--") == "my-kit"
    assert len(hosting.project_name("a" * 80)) == 58


def test_publish_to_cloudflare_creates_project_once_and_deploys(cloudflare):
    with session_scope() as s:
        b = _biz(s, payment_link_url="https://buy.stripe.com/x", payment_link_id="plink_x")
        url = hosting.publish_site(s, b)
        assert url == "https://kit-co.pages.dev/" and b.site_url == url
        s.add(ContentPiece(business_id=b.id, kind="seo_article", title="T", slug="t", body="<p>x</p>", published=True))
        s.flush()
        hosting.publish_site(s, b)  # republish with the article
        posts = [c for c in cloudflare["http"] if c[0] == "POST"]
        assert len(posts) == 1 and posts[0][2] == {"name": "kit-co", "production_branch": "main"}
        assert len(cloudflare["deploy"]) == 2
        cmd, token, acct = cloudflare["deploy"][-1]
        assert cmd[-5:] == ["--project-name", "kit-co", "--branch", "main", "--commit-dirty=true"]
        assert (token, acct) == ("cf-test", "acc123")
        html = open(os.path.join(config.settings.sites_dir, "kit-co", "index.html")).read()
        # static page on a private server: buy goes straight to Stripe, no forms/pixel pointing at localhost
        assert "href='https://buy.stripe.com/x'" in html and "localhost" not in html
        assert "blog/t/" in html and "https://kit-co.pages.dev/" in html
        assert os.path.isfile(os.path.join(config.settings.sites_dir, "kit-co", "blog", "t", "index.html"))


def test_static_page_uses_public_api_when_available(cloudflare, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://engine.example.com")
    config.reload_settings()
    with session_scope() as s:
        b = _biz(s, payment_link_url="https://buy.stripe.com/x")
        hosting.publish_site(s, b)
        html = open(os.path.join(config.settings.sites_dir, "kit-co", "index.html")).read()
        assert "https://engine.example.com/s/kit-co/buy" in html          # tracked checkout clicks
        assert "https://engine.example.com/api/public/kit-co/inquiry" in html
        assert "https://engine.example.com/api/public/kit-co/pv" in html  # view counter


def test_cloudflare_missing_credentials(monkeypatch):
    monkeypatch.setenv("SITE_HOST", "cloudflare_pages")
    config.reload_settings()
    with session_scope() as s:
        with pytest.raises(hosting.HostingError):
            hosting.publish_site(s, _biz(s))


def test_delivery_mode(monkeypatch, production):
    monkeypatch.setenv("SITE_HOST", "cloudflare_pages")
    config.reload_settings()
    assert stripe_client.delivery_mode() is None            # nothing can deliver -> no payments
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_FROM", "shop@example.com")
    config.reload_settings()
    assert stripe_client.delivery_mode() == "email"
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://engine.example.com")
    config.reload_settings()
    assert stripe_client.delivery_mode() == "page"


def test_email_delivery_after_paid_session(monkeypatch, tmp_path):
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_FROM", "shop@example.com")
    config.reload_settings()
    sent = []
    monkeypatch.setattr(email_client, "send", lambda to, subj, body, **kw: sent.append((to, kw["attachments"][0][0])))
    product = tmp_path / "p.html"
    product.write_text("<h1>The kit</h1>")
    with session_scope() as s:
        b = _biz(s, payment_link_id="plink_e", launch_steps={"delivery": "email", "product_path": str(product)})
        sess = {"id": "cs_e", "payment_status": "paid", "payment_link": "plink_e", "amount_total": 1900,
                "payment_intent": "pi_e", "customer_details": {"email": "buyer@example.com"}}
        assert stripe_client.record_session(s, b, sess)
        assert not stripe_client.record_session(s, b, sess)  # no duplicate sale or delivery
        agent = b.agent_id
        from app.models import Agent
        assert deliver_by_email(s, s.get(Agent, agent)) == 1
        assert deliver_by_email(s, s.get(Agent, agent)) == 0  # never sent twice
        assert sent == [("buyer@example.com", "kit-co.html")]
        assert s.scalars(select(Delivery)).one().status == "sent"


def test_payment_link_email_mode_uses_hosted_confirmation(monkeypatch, production):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_FROM", "shop@example.com")
    monkeypatch.setenv("SITE_HOST", "cloudflare_pages")
    config.reload_settings()
    seen = {}

    def fake_req(method, path, data=None, params=None):
        seen[path] = data
        return {"id": {"/products": "prod_1", "/prices": "price_1"}.get(path, "plink_1"), "url": "https://buy.stripe.com/1"}
    monkeypatch.setattr(stripe_client, "_req", fake_req)
    with session_scope() as s:
        link = stripe_client.create_payment_link(_biz(s))
    assert link["delivery"] == "email"
    assert seen["/payment_links"]["after_completion[type]"] == "hosted_confirmation"
