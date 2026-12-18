import httpx
import pytest

from tests.fakes import FakeLLM, source_transport


def test_policy_split_must_sum_to_100(env):
    from app import db
    from app.policy import get_policy, set_policy
    with db.session_scope() as s:
        with pytest.raises(ValueError):
            set_policy(s, {"reinvest_pct": 70})
        p = set_policy(s, {"reinvest_pct": 60, "reserve_pct": 25, "owner_pct": 15})
        assert p["reinvest_pct"] == 60
        with pytest.raises(ValueError):
            set_policy(s, {"not_a_key": 1})


def test_policy_clamped_by_hard_caps(env, monkeypatch):
    from app import config, db
    from app.policy import get_policy, set_policy
    monkeypatch.setenv("HARD_MAX_AGENTS", "3")
    config.reload_settings()
    with db.session_scope() as s:
        set_policy(s, {"max_agents": 500})
        assert get_policy(s)["max_agents"] == 3


def test_hard_filters():
    from app.research.scoring import hard_filter
    assert "physical" in hard_filter("custom mugs with worldwide shipping", "guide")
    assert "liability" in hard_filter("crypto signals for beginners", "guide")
    assert "not yet buildable" in hard_filter("a saas", "saas")
    assert hard_filter("invoice tracker for freelancers", "spreadsheet_template") is None


def test_llm_unavailable_without_key(env):
    from app import db, llm
    from app.factory.spawner import get_master
    with db.session_scope() as s:
        with pytest.raises(llm.LLMUnavailable):
            llm.call(s, get_master(s), purpose="x", system="s", prompt="p")


def test_budget_blocks_calls(env):
    from app import db, llm
    from app.factory.spawner import get_master, spawn_business
    from app.models import Expense
    llm.set_backend(FakeLLM())
    with db.session_scope() as s:
        agent, biz = spawn_business(s, get_master(s), budget_usd=1.0, funded_from="owner_seed")
        s.add(Expense(business_id=biz.id, agent_id=agent.id, category="api", amount_usd=0.99))
        s.flush()
        with pytest.raises(llm.BudgetExceeded):
            llm.call(s, agent, business=biz, purpose="x", system="s", prompt="p", max_tokens=4000)


def test_spawn_limits(env):
    from app import db
    from app.factory.spawner import get_master, spawn_business
    from app.policy import set_policy
    with db.session_scope() as s:
        set_policy(s, {"max_agents": 1})
        m = get_master(s)
        spawn_business(s, m, budget_usd=5, funded_from="owner_seed")
        with pytest.raises(PermissionError):
            spawn_business(s, m, budget_usd=5, funded_from="owner_seed")


def test_no_expansion_without_real_sales(env):
    from app import db
    from app.factory.spawner import expansion_check, get_master, spawn_business
    with db.session_scope() as s:
        _, biz = spawn_business(s, get_master(s), budget_usd=5, funded_from="owner_seed")
        biz.stage = "live"
        ok, reasons, _ = expansion_check(s, biz)
        assert not ok and any("real sale" in r for r in reasons)


def test_research_insufficient_evidence_is_reported(env):
    from app import db, llm
    from app.factory.spawner import get_master, spawn_business
    from app.research import agent as research
    from app.research.sources import Sources
    llm.set_backend(FakeLLM())
    empty = httpx.MockTransport(lambda r: httpx.Response(403))
    with db.session_scope() as s:
        agent, biz = spawn_business(s, get_master(s), budget_usd=5, funded_from="owner_seed")
        with pytest.raises(research.ResearchInsufficient):
            research.run(s, agent, biz, Sources(httpx.Client(transport=empty), min_interval=0))


def test_sources_parse(env):
    from app.research.sources import Sources
    rep = Sources(httpx.Client(transport=source_transport()), min_interval=0).gather("invoice tracker", ("freelancing",))
    srcs = {i.source for i in rep.items}
    assert {"reddit", "hackernews", "google_suggest"} <= srcs
    assert any("stackexchange" in e for e in rep.errors)  # failures are reported, not hidden


def test_guide_and_web_tool_builders(env):
    from app import db, llm
    from app.factory.spawner import get_master, spawn_business
    from app.models import Opportunity
    from app.products import builder, qa
    llm.set_backend(FakeLLM())
    with db.session_scope() as s:
        agent, biz = spawn_business(s, get_master(s), budget_usd=20, funded_from="owner_seed")
        builder.ensure_workspace(agent)
        for kind in ("guide", "web_tool"):
            opp = Opportunity(agent_id=agent.id, title=kind, product_kind=kind, concept="c", audience="freelancers",
                              problem="p", price_usd=19)
            s.add(opp)
            s.flush()
            biz.brand = {}
            prod = builder.build(s, agent, biz, opp)
            report = qa.run(s, agent, biz, opp, prod)
            assert report["passed"], report


def test_gumroad_ping_requires_secret(env, monkeypatch):
    from app import config
    from app.launch.providers import Gumroad, ProviderError
    monkeypatch.setenv("GUMROAD_PING_SECRET", "s3cret")
    config.reload_settings()
    with pytest.raises(ProviderError):
        Gumroad.parse_ping({"sale_id": "1", "price": "900"}, "wrong")
    sale = Gumroad.parse_ping({"sale_id": "1", "product_id": "p", "price": "900", "test": "true"}, "s3cret")
    assert sale.amount_cents == 900 and sale.is_test


def test_kill_switch_halts(env):
    from app import db
    from app.models import Business
    from app.orchestrator import tick
    from app.policy import set_policy
    with db.session_scope() as s:
        set_policy(s, {"kill_switch": True, "auto_start_first_business": True})
        assert tick(s)["status"] == "kill_switch"
        assert s.query(Business).count() == 0


def test_broken_web_tool_fails_qa(env, tmp_path):
    import os
    from app.models import Product
    from app.products import qa
    if not os.environ.get("CHROMIUM_PATH"):
        pytest.skip("no browser")
    page = tmp_path / "index.html"
    page.write_text("<html><body><p>" + "x " * 40 + "</p><input id=a><script>undefinedFn()</script></body></html>")
    checks, _ = qa.automated_checks(Product(kind="web_tool", files=[str(page)], name="t"))
    render = next(c for c in checks if c["name"] == "renders")
    assert not render["passed"] and "undefinedFn" in render["detail"]


def test_dashboard_empty_state(env):
    from fastapi.testclient import TestClient
    from app.api.main import app
    with TestClient(app) as c:
        for p in ("/", "/agents", "/research", "/approvals", "/settings", "/events", "/api/summary"):
            assert c.get(p, auth=("owner", "test-pass")).status_code == 200, p
        assert c.get("/health").json()["worker_ok"] is False
        r = c.post("/actions/start_first_business", auth=("owner", "test-pass"),
                   headers={"origin": "https://evil.example"}, follow_redirects=False)
        assert r.status_code == 403  # CSRF guard
        r = c.post("/actions/start_first_business", auth=("owner", "test-pass"), follow_redirects=False)
        assert r.status_code == 303
