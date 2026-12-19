from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app import config


class Base(DeclarativeBase):
    pass


_engine = None
SessionLocal = sessionmaker(expire_on_commit=False)


def init_engine(url: str | None = None):
    global _engine
    url = url or config.settings.database_url
    kwargs = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        # The web server and the worker thread share one file: wait for locks instead of failing,
        # and use WAL so readers don't block the writer.
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    _engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):
        from sqlalchemy import event

        @event.listens_for(_engine, "connect")
        def _sqlite_pragmas(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()
    SessionLocal.configure(bind=_engine)
    from app import models  # noqa: F401  (register tables)

    Base.metadata.create_all(_engine)
    _add_missing_columns(_engine)
    return _engine


def _add_missing_columns(eng) -> None:
    """Tiny forward-only migration: add columns that newer code defines but an existing table lacks."""
    from sqlalchemy import inspect, text

    insp = inspect(eng)
    with eng.begin() as conn:
        for table in Base.metadata.sorted_tables:
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name not in have and col.nullable:
                    conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(eng.dialect)}'))


def engine():
    if _engine is None:
        init_engine()
    return _engine


def durable_add(s, obj) -> None:
    """Add a record that must survive even if the surrounding transaction rolls back
    (audit entries, approval requests, notifications)."""
    s.add(obj)
    s.flush()
    cols = {c.key: getattr(obj, c.key) for c in obj.__mapper__.column_attrs if c.key != "id"}
    s.info.setdefault("durable", []).append((type(obj), cols))


def _persist_durable(specs) -> None:
    for cls, cols in specs:
        s = SessionLocal()
        try:
            s.add(cls(**cols))
            s.commit()
        except Exception:  # e.g. FK to a row that was rolled back: keep the record, drop the link
            s.rollback()
            if cols.get("agent_id") is not None:
                s.add(cls(**(cols | {"agent_id": None})))
                s.commit()
        finally:
            s.close()


@contextmanager
def session_scope():
    engine()
    s = SessionLocal()
    try:
        yield s
        s.commit()
    except BaseException:
        specs = s.info.get("durable", [])
        s.rollback()
        s.close()
        if specs:
            _persist_durable(specs)
        raise
    finally:
        s.close()
