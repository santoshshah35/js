import hashlib
import hmac
import json
import time

import pytest
from sqlalchemy import select

from app import config
from app.agents import factory, research
from app.core import get_policy, get_state
from app.db import session_scope
from app.finance import agent_pnl, record, totals, treasury
from app.integrations import stripe_client
from app.llm import LLMError, MockProvider, complete_json
from app.models import ApprovalRequest, AuditLog, Business, Opportunity, Task, Transaction
from app.safety import (
    ApprovalRequired, KillSwitchActive, LimitExceeded, PermissionDenied, authorize_spend, require_permission,
)
from app.worker import tick


def _root(s, budget=10):
    return factory.create_agent(s, name="root", budget=budget)


# ----------------------------------------------------------------- scoring / research
def test_score_rewards_good_and_penalises_bad():
    best = {k: (10 if up else 0) for k, (_, up) in research.CRITERIA.items()}
    worst = {k: (0 if up else 10) for k, (_, up) in research.CRITERIA.items()}
    assert research.score(best) == 100 and research.score(worst) == 0


def test_research_selects_automatable_low_risk_and_detects_duplicates():
    with session_scope() as s:
        a = _root(s)
        research.run(s, a, None)
        sel = s.scalars(select(Opportunity).where(Opportunity.status == "selected")).all()
        assert len(sel) == 1 and sel[0].scores["fully_automatable"]
        assert a.stage == "building"
        b = factory.create_agent(s, name="other", budget=10)
        research.run(s, b, None)
        niches = [o.niche for o in s.scalars(select(Opportunity).where(Opportunity.status == "selected"))]
        assert len(niches) == len(set(niches)), "two agents must not pick the same niche"


# ----------------------------------------------------------------- safety
def test_permissions():
    with session_scope() as s:
        require_permission(s, "builder", "stripe_create_payment_link")
        with pytest.raises(PermissionDenied):
            require_permission(s, "sales", "spawn_agent")
        with pytest.raises(PermissionDenied):
            require_permission(s, "support", "stripe_create_payment_link")


def test_spend_limits_and_kill_switch():
    with session_scope() as s:
        a = _root(s, budget=5)
        a.daily_spend_limit = 3
        authorize_spend(s, a, 1, "llm_api")
        record(s, agent_id=a.id, kind="expense", category="llm_api", amount=2.5, source="llm")
        with pytest.raises(LimitExceeded):
            authorize_spend(s, a, 1, "llm_api")  # daily limit
        a.daily_spend_limit = 100
        with pytest.raises(LimitExceeded):
            authorize_spend(s, a, 3, "llm_api")  # budget 5 - 2.5 spent
        get_policy(s).global_daily_spend_limit = 2
        with pytest.raises(LimitExceeded):
            authorize_spend(s, a, 0.5, "llm_api")  # global limit
        get_policy(s).global_daily_spend_limit = 100
        get_state(s).kill_switch = True
        with pytest.raises(KillSwitchActive):
            authorize_spend(s, a, 0.1, "llm_api")
        assert s.scalars(select(AuditLog).where(AuditLog.allowed.is_(False))).all()


def test_large_spend_needs_approval_and_approval_survives_rollback():
    with session_scope() as s:
        a = _root(s, budget=500)
        a.daily_spend_limit = 500
        get_policy(s).global_daily_spend_limit = 500
        aid = a.id
    with pytest.raises(ApprovalRequired):
        with session_scope() as s:
            from app.models import Agent
            authorize_spend(s, s.get(Agent, aid), 50, "infra")
    with session_scope() as s:
        appr = s.scalars(select(ApprovalRequest)).all()
        assert len(appr) == 1 and appr[0].status == "pending"  # durable despite rollback
        appr[0].status = "approved"
    with session_scope() as s:
        from app.models import Agent
        authorize_spend(s, s.get(Agent, aid), 50, "infra")
        assert s.scalars(select(ApprovalRequest)).one().status == "executed"


def test_cold_outreach_requires_approval():
    with session_scope() as s:
        from app.safety import require_approval
        with pytest.raises(ApprovalRequired):
            require_approval(s, None, "send_email_cold", business_id=1, lead_ids=[1, 2])


# ----------------------------------------------------------------- production safety
def test_production_refuses_mock_and_simulation(production):
    with session_scope() as s:
        a = _root(s)
        with pytest.raises(LLMError):
            complete_json(s, a, "research", "opportunities", "", "", {}, provider=MockProvider())
        with pytest.raises(RuntimeError):
            record(s, agent_id=a.id, kind="revenue", category="sale", amount=1, source="x", simulated=True)


def test_production_totals_exclude_simulated(monkeypatch):
    with session_scope() as s:
        a = _root(s)
        record(s, agent_id=a.id, kind="revenue", category="sale", amount=100, source="simulation",
               external_id="s1", simulated=True)
        assert totals(s)["revenue"] == 100
    monkeypatch.setenv("MODE", "production")
    config.reload_settings()
    with session_scope() as s:
        assert totals(s)["revenue"] == 0


# ----------------------------------------------------------------- finance
def test_policy_split_and_idempotent_ledger():
    with session_scope() as s:
        a = _root(s)
        assert record(s, agent_id=a.id, kind="revenue", category="sale", amount=100, source="stripe",
                      external_id="cs_1")
        assert record(s, agent_id=a.id, kind="revenue", category="sale", amount=100, source="stripe",
                      external_id="cs_1") is None
        record(s, agent_id=a.id, kind="expense", category="llm_api", amount=20, source="llm")
        t = treasury(s)
        assert t["net_profit"] == 80
        assert (t["reinvest_pool"], t["operating_reserve"], t["owner_withdrawable"]) == (40, 24, 16)


def test_fraud_flag_on_spike():
    with session_scope() as s:
        a = _root(s)
        biz = Business(agent_id=a.id, name="B", slug="b", niche="n", category="digital_product", price_usd=10)
        s.add(biz)
        s.flush()
        for i in range(5):
            record(s, agent_id=a.id, business_id=biz.id, kind="revenue", category="sale", amount=10,
                   source="stripe", external_id=f"c{i}")
        tx = record(s, agent_id=a.id, business_id=biz.id, kind="revenue", category="sale", amount=500,
                    source="stripe", external_id="big")
        assert tx.flagged


# ----------------------------------------------------------------- spawning
def test_spawn_rules():
    with session_scope() as s:
        a = _root(s)
        a.stage = "operating"
        ok, reasons = factory.spawn_eligibility(s, a)
        assert not ok and any("reinvestment" in r for r in reasons)
        assert factory.spawn(s, a) is None
        record(s, agent_id=a.id, kind="revenue", category="sale", amount=200, source="stripe", external_id="x")
        pol = get_policy(s)
        pol.new_agent_budget = 15
        child = factory.spawn(s, a)
        assert child and child.depth == 1 and child.parent_id == a.id
        assert factory.spawn(s, a) is None, "cooldown must block an immediate second spawn"
        get_state(s).last_spawn_at = None
        pol.max_depth = 1
        ok, reasons = factory.spawn_eligibility(s, child)
        assert any("depth" in r for r in reasons)


def test_spawn_over_threshold_requires_approval():
    with session_scope() as s:
        a = _root(s)
        record(s, agent_id=a.id, kind="revenue", category="sale", amount=1000, source="stripe", external_id="x")
        get_policy(s).new_agent_budget = 50  # >= approval_threshold (20)
        with pytest.raises(ApprovalRequired):
            factory.spawn(s, a)


def test_spawn_requires_real_revenue_in_production(production):
    with session_scope() as s:
        a = _root(s)
        ok, reasons = factory.spawn_eligibility(s, a)
        assert "no real revenue yet in the network" in reasons


def test_profit_share_to_parent():
    with session_scope() as s:
        p = _root(s)
        c = factory.create_agent(s, name="c", budget=10, parent=p)
        record(s, agent_id=c.id, kind="revenue", category="sale", amount=100, source="stripe", external_id="y")
        from app.finance import apply_profit_share
        assert apply_profit_share(s, c) == 20
        assert apply_profit_share(s, c) == 0
        assert agent_pnl(s, p.id)["transfer_in"] == 20
        assert totals(s)["revenue"] == 100  # transfers don't double count


# ----------------------------------------------------------------- stripe
def test_stripe_webhook_signature():
    secret, payload = "whsec_test", b'{"a":1}'
    ts = int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    assert stripe_client.verify_webhook(payload, f"t={ts},v1={sig}", secret)
    assert not stripe_client.verify_webhook(payload, f"t={ts},v1=deadbeef", secret)
    assert not stripe_client.verify_webhook(payload, f"t={ts - 1000},v1={sig}", secret)


def test_record_paid_session_once():
    with session_scope() as s:
        a = _root(s)
        biz = Business(agent_id=a.id, name="B", slug="b2", niche="n", category="digital_product", price_usd=19,
                       payment_link_id="plink_1")
        s.add(biz)
        s.flush()
        sess = {"id": "cs_9", "payment_status": "paid", "payment_link": "plink_1", "amount_total": 1900,
                "payment_intent": {"id": "pi_1", "latest_charge": {"balance_transaction": {"fee": 85}}},
                "customer_details": {"email": "buyer@example.com"}}
        assert stripe_client.record_session(s, biz, sess)
        assert not stripe_client.record_session(s, biz, sess)
        assert not stripe_client.record_session(s, biz, sess | {"id": "cs_10", "payment_status": "unpaid"})
        pnl = agent_pnl(s, a.id)
        assert pnl["revenue"] == 19 and pnl["expenses"] == pytest.approx(0.85)


# ----------------------------------------------------------------- end to end (dev mode, mock LLM)
def test_full_lifecycle_dev_mode():
    with session_scope() as s:
        a = _root(s, budget=10)
        aid = a.id
    tick()  # research
    tick()  # build + launch
    with session_scope() as s:
        biz = s.scalars(select(Business)).one()
        assert biz.status == "site_published" and biz.simulated  # no Stripe key -> not live
        assert biz.launch_steps["product"] and biz.launch_steps["site"]
        # simulated sales (dev only) -> profit
        for i in range(20):
            record(s, agent_id=aid, business_id=biz.id, kind="revenue", category="sale", amount=biz.price_usd,
                   source="simulation", external_id=f"sim{i}", simulated=True)
        get_policy(s).new_agent_budget = 15
        from datetime import timedelta
        from app.models import now
        for t in s.scalars(select(Task).where(Task.kind == "evaluate_network")):
            t.updated_at = now() - timedelta(hours=2)
    # run until CEO evaluation spawns a child
    for _ in range(6):
        tick()
    with session_scope() as s:
        from app.models import Agent
        agents = s.scalars(select(Agent)).all()
        assert len(agents) == 2, [t.kind + ":" + t.status for t in s.scalars(select(Task))]
        child = [x for x in agents if x.parent_id == aid][0]
        assert child.budget == 15 and child.stage in ("building", "operating")
        failed = s.scalars(select(Task).where(Task.status == "failed")).all()
        assert not failed, [(t.kind, t.last_error) for t in failed]


def test_api_smoke():
    from fastapi.testclient import TestClient

    from app.api import create_app
    c = TestClient(create_app())
    assert c.get("/health").json()["status"] == "ok"
    r = c.post("/api/agents", json={"name": "root", "budget": 10})
    assert r.status_code == 200
    aid = r.json()["id"]
    assert c.post("/api/worker/tick").status_code == 200
    c.post("/api/worker/tick")
    biz = c.get("/api/businesses").json()[0]
    assert c.get(f"/s/{biz['slug']}/").status_code == 200
    assert c.post(f"/api/public/{biz['slug']}/inquiry", data={"email": "a@b.co", "message": "refund please"}).status_code == 200
    assert c.post(f"/api/dev/simulate-sale/{biz['id']}").json()["simulated"]
    ov = c.get("/api/overview").json()
    assert ov["total_businesses"] == 1 and ov["treasury"]["revenue"] > 0
    assert c.put("/api/policy", json={"reinvest_pct": 60}).status_code == 400  # must total 100
    assert c.put("/api/policy", json={"reinvest_pct": 60, "operating_pct": 20}).status_code == 200
    assert c.post(f"/api/agents/{aid}/pause").json()["status"] == "paused"
    assert c.post("/api/kill-switch", json={"active": True, "reason": "test"}).json()["kill_switch"]
    assert c.post("/api/worker/tick").json() == {"kill_switch": True}
    assert c.get("/s/../../etc/passwd").status_code == 404


def test_admin_token_enforced(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "secret")
    config.reload_settings()
    from fastapi.testclient import TestClient

    from app.api import create_app
    c = TestClient(create_app())
    assert c.get("/api/overview").status_code == 401
    assert c.get("/api/overview", headers={"Authorization": "Bearer secret"}).status_code == 200


def test_webhook_records_revenue(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_x")
    config.reload_settings()
    from fastapi.testclient import TestClient

    from app.api import create_app
    c = TestClient(create_app())
    with session_scope() as s:
        a = _root(s)
        s.add(Business(agent_id=a.id, name="W", slug="w", niche="n", category="digital_product", price_usd=9,
                       payment_link_id="plink_w"))
    sess = {"id": "cs_w", "payment_status": "paid", "payment_link": "plink_w", "amount_total": 900,
            "payment_intent": "pi_w"}
    monkeypatch.setattr(stripe_client, "retrieve_session", lambda sid: sess)
    body = json.dumps({"type": "checkout.session.completed", "data": {"object": sess}}).encode()
    ts = int(time.time())
    sig = hmac.new(b"whsec_x", f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    assert c.post("/webhooks/stripe", content=body, headers={"Stripe-Signature": f"t={ts},v1=bad"}).status_code == 400
    assert c.post("/webhooks/stripe", content=body, headers={"Stripe-Signature": f"t={ts},v1={sig}"}).status_code == 200
    with session_scope() as s:
        tx = s.scalars(select(Transaction).where(Transaction.kind == "revenue")).one()
        assert tx.amount == 9 and tx.source == "stripe" and not tx.simulated


def test_anthropic_provider_request_and_cost_tracking(monkeypatch):
    """Exercises the real provider code with a stubbed SDK client (no network)."""
    from types import SimpleNamespace

    from app import llm
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    config.reload_settings()
    seen = {}

    def create(**kw):
        seen.update(kw)
        return SimpleNamespace(stop_reason="end_turn", model="claude-opus-5-5",
                               content=[SimpleNamespace(type="text", text='{"ok": true}')],
                               usage=SimpleNamespace(input_tokens=1000, output_tokens=500))
    prov = llm.AnthropicProvider()
    prov.client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)),
                                  messages=SimpleNamespace(create=create))
    with session_scope() as s:
        a = _root(s, budget=5)
        out = complete_json(s, a, "research", "x", "sys", "prompt", {"type": "object"}, provider=prov)
        assert out == {"ok": True}
        assert seen["output_config"]["format"]["type"] == "json_schema" and seen["fallbacks"] == "default"
        exp = agent_pnl(s, a.id)["expenses"]
        assert exp == pytest.approx((1000 * 4 + 500 * 20) / 1e6)
    seen.clear()

    def refuse(**kw):
        return SimpleNamespace(stop_reason="refusal", content=[], usage=None, model="m")
    prov.client.beta.messages.create = refuse
    with pytest.raises(LLMError):
        prov.complete("s", "p", {}, "x")


def test_production_requires_admin_token(production):
    from app.api import create_app
    with pytest.raises(RuntimeError):
        create_app()


def test_live_view_explains_each_agent():
    from fastapi.testclient import TestClient

    from app.api import create_app
    c = TestClient(create_app())
    c.post("/api/agents", json={"name": "root", "budget": 10})
    c.post("/api/worker/tick")
    c.post("/api/worker/tick")
    biz = c.get("/api/businesses").json()[0]
    c.post(f"/api/dev/simulate-sale/{biz['id']}")
    a = c.get("/api/live").json()[0]
    assert a["ai"]["provider"] == "mock" and a["ai"]["calls"] >= 2
    assert a["stage"] == "earning" and a["earnings"]["revenue"] == biz["price_usd"] and a["earnings"]["sales"] == 1
    texts = " | ".join(x["text"] for x in a["activity"])
    for phrase in ("Researched 6 business ideas", "Wrote the business plan", "Wrote the product", "Published the website",
                   "Sale: $"):
        assert phrase in texts, texts
    assert a["now"]["state"] in ("idle", "queued", "working", "waiting") and a["now"]["text"]
    feed = c.get("/api/activity").json()
    assert feed and feed[0]["agent"] == "root"


def test_live_view_explains_waiting():
    from app.live import _why
    assert "free-tier limit" in _why("LimitExceeded: Gemini free-tier rate limit reached; will retry later")
    assert "approval" in _why("ApprovalRequired: 'send_email_cold' requires owner approval (#3)")
    assert "key was rejected" in _why("LLMError: ... API key not valid ...")
