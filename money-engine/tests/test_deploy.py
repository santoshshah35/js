"""Settings and startup behaviour used by the Render deployment."""
import time

from sqlalchemy import create_engine, inspect, text

from app import config, db


def test_database_url_normalised_for_psycopg3():
    assert config._db_url("postgres://u:p@h/d") == "postgresql+psycopg://u:p@h/d"
    assert config._db_url("postgresql://u:p@h:5432/d") == "postgresql+psycopg://u:p@h:5432/d"
    assert config._db_url("sqlite:///x.db") == "sqlite:///x.db"


def test_public_url_falls_back_to_render_external_url(monkeypatch):
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://money-engine.onrender.com")
    st = config.reload_settings()
    assert st.public_base_url == "https://money-engine.onrender.com" and st.api_is_public


def test_site_host_auto(monkeypatch):
    monkeypatch.setenv("SITE_HOST", "auto")
    assert config.reload_settings().site_host == "local"
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "t")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "a")
    assert config.reload_settings().site_host == "cloudflare_pages"


def test_missing_columns_are_added(tmp_path):
    url = f"sqlite:///{tmp_path}/old.db"
    eng = create_engine(url)
    with eng.begin() as c:  # a businesses table from before product_html existed
        c.execute(text("CREATE TABLE businesses (id INTEGER PRIMARY KEY, agent_id INTEGER, name VARCHAR(120), "
                       "slug VARCHAR(120), niche VARCHAR(200), category VARCHAR(60))"))
    db.init_engine(url)
    assert "product_html" in {c["name"] for c in inspect(db.engine()).get_columns("businesses")}


def test_embedded_worker_ticks(monkeypatch):
    monkeypatch.setenv("WORKER_TICK_SECONDS", "0.05")
    config.reload_settings()
    from app.core import get_state
    from app.db import session_scope
    from app.worker import start_in_background
    stop = start_in_background()
    time.sleep(0.5)
    stop.set()
    time.sleep(0.1)
    with session_scope() as s:
        assert get_state(s).worker_cycles >= 2


def test_production_needs_llm_key_before_creating_agents(monkeypatch, production):
    monkeypatch.setenv("ADMIN_TOKEN", "t")
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    config.reload_settings()
    from fastapi.testclient import TestClient

    from app.api import create_app
    c = TestClient(create_app())
    r = c.post("/api/agents", json={"name": "root", "budget": 10}, headers={"Authorization": "Bearer t"})
    assert r.status_code == 400 and "ANTHROPIC_API_KEY" in r.json()["detail"]


def test_rejected_api_key_is_reported_plainly(monkeypatch):
    from sqlalchemy import select

    from app import worker
    from app.agents import factory
    from app.db import session_scope
    from app.models import Notification, Task

    def boom(*_):
        raise RuntimeError("AuthenticationError: 401 invalid x-api-key")
    monkeypatch.setitem(worker.HANDLERS, "find_opportunities", boom)
    with session_scope() as s:
        a = factory.create_agent(s, name="r", budget=10)
        s.add(Task(agent_id=a.id, role="research", kind="find_opportunities"))
    worker.tick()
    with session_scope() as s:
        msgs = [n.message for n in s.scalars(select(Notification))]
        assert any("API key was rejected" in m for m in msgs)
