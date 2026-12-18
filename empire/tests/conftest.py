import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    # TEST_DATABASE_URL=postgresql://... runs the suite against a real Postgres (tables are reset per test).
    monkeypatch.setenv("DATABASE_URL", os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OWNER_PASSWORD", "test-pass")
    monkeypatch.setenv("LEMONSQUEEZY_API_KEY", "test-key")
    monkeypatch.setenv("LEMONSQUEEZY_WEBHOOK_SECRET", "whsec")
    monkeypatch.setenv("RESEARCH_WEB_SEARCH", "1")
    if Path("/opt/pw-browsers/chromium").exists():
        monkeypatch.setenv("CHROMIUM_PATH", "/opt/pw-browsers/chromium")
    for k in ("ANTHROPIC_API_KEY", "REDIS_URL", "NOTIFY_WEBHOOK_URL", "GUMROAD_ACCESS_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    from app import config, db, llm
    config.reload_settings()
    db.init_engine()
    if os.environ.get("TEST_DATABASE_URL"):
        from sqlalchemy import text
        with db.engine().begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    db.create_all()
    yield tmp_path
    llm.set_backend(None)
