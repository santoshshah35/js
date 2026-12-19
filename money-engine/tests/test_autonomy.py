"""Full autonomy ("god mode"): no approval prompts for spending/spawning, but hard limits and
legal approvals still hold."""
import pytest
from sqlalchemy import select

from app import config
from app.agents import factory
from app.core import get_policy
from app.db import session_scope
from app.finance import record
from app.models import Agent
from app.safety import ApprovalRequired, LimitExceeded, authorize_spend, require_approval
from app.worker import tick


@pytest.fixture
def full(monkeypatch):
    monkeypatch.setenv("AUTONOMY", "full")
    monkeypatch.setenv("HARD_DAILY_SPEND_CAP", "20")
    config.reload_settings()


def test_preset_applied_on_first_policy(full):
    with session_scope() as s:
        p = get_policy(s)
        assert p.full_autonomy and p.global_daily_spend_limit == 20 and p.max_agents == 20


def test_hard_daily_cap_still_blocks(full):
    with session_scope() as s:
        a = factory.create_agent(s, name="r", budget=100)
        a.daily_spend_limit = 100
        record(s, agent_id=a.id, kind="expense", category="infra", amount=19, source="owner")
        with pytest.raises(LimitExceeded):
            authorize_spend(s, a, 5, "infra")  # 19 + 5 > hard daily cap of $20


def test_spend_over_threshold_needs_no_approval(full, monkeypatch):
    monkeypatch.setenv("HARD_DAILY_SPEND_CAP", "200")
    config.reload_settings()
    with session_scope() as s:
        get_policy(s).global_daily_spend_limit = 200
        a = factory.create_agent(s, name="r", budget=500)
        a.daily_spend_limit = 500
        authorize_spend(s, a, 50, "infra")  # >= $20 threshold, allowed without a prompt


def test_hard_cap_cannot_be_raised_from_dashboard(full):
    from fastapi.testclient import TestClient

    from app.api import create_app
    c = TestClient(create_app())
    assert c.put("/api/policy", json={"global_daily_spend_limit": 500}).status_code == 400
    with session_scope() as s:
        get_policy(s).global_daily_spend_limit = 500  # even a direct DB edit is clamped
    with session_scope() as s:
        assert get_policy(s).global_daily_spend_limit == 20


def test_spawn_over_threshold_without_approval(full):
    with session_scope() as s:
        a = factory.create_agent(s, name="r", budget=10)
        record(s, agent_id=a.id, kind="revenue", category="sale", amount=1000, source="stripe", external_id="x")
        get_policy(s).new_agent_budget = 50
        assert factory.spawn(s, a) is not None


def test_legal_actions_still_need_approval(full):
    with session_scope() as s:
        for action in ("send_email_cold", "legal_commitment", "refund", "account_ownership_change"):
            with pytest.raises(ApprovalRequired):
                require_approval(s, None, action, x=1)


def test_auto_start_first_agent(monkeypatch):
    monkeypatch.setenv("AUTO_START_BUDGET", "10")
    config.reload_settings()
    tick()
    tick()
    with session_scope() as s:
        agents = s.scalars(select(Agent)).all()
        assert len(agents) == 1 and agents[0].budget == 10
