import os

import pytest

from app import config, db


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("MODE", "development")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    # Set TEST_DATABASE_URL=postgresql+psycopg://... to run the suite against PostgreSQL.
    monkeypatch.setenv("DATABASE_URL", os.getenv("TEST_DATABASE_URL") or f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("SITES_DIR", str(tmp_path / "sites"))
    monkeypatch.setenv("WORKSPACES_DIR", str(tmp_path / "ws"))
    for k in ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET", "ADMIN_TOKEN", "SMTP_HOST", "NOTIFY_WEBHOOK_URL",
              "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    config.reload_settings()
    if os.getenv("TEST_DATABASE_URL"):
        db.Base.metadata.drop_all(db.init_engine())
    db.init_engine()
    yield
    db.engine().dispose()


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setenv("MODE", "production")
    config.reload_settings()
    yield
    monkeypatch.setenv("MODE", "development")
    config.reload_settings()
