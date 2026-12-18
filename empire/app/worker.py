"""24/7 background worker: runs the master tick on an interval with crash recovery.

Run with ``python -m app.worker``. In Docker it is restarted automatically
(restart: unless-stopped); state lives in PostgreSQL so a restart resumes
exactly where it left off (pending tasks keep their retry schedule).
"""
from __future__ import annotations

import logging
import signal
import time

from app import config, db, ops
from app.orchestrator import Context, TickLock, tick

log = logging.getLogger("empire.worker")
_running = True


def _stop(*_):
    global _running
    _running = False


def run_forever() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    db.create_all()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    ctx = Context()
    failures = 0
    log.info("worker started; interval=%ss", config.settings.worker_interval_seconds)
    while _running:
        started = time.monotonic()
        try:
            with TickLock() as acquired:
                if acquired:
                    with db.session_scope() as s:
                        result = tick(s, ctx)
                    log.info("tick: %s", result)
            failures = 0
        except Exception as exc:  # crash recovery: log, notify, back off, keep going
            failures += 1
            log.exception("tick crashed")
            try:
                with db.session_scope() as s:
                    ops.record(s, "worker.crash", f"tick crashed ({failures}x): {exc}", level="error")
            except Exception:
                pass
            time.sleep(min(600, 10 * 2 ** failures))
        elapsed = time.monotonic() - started
        for _ in range(int(max(1, config.settings.worker_interval_seconds - elapsed))):
            if not _running:
                break
            time.sleep(1)
    log.info("worker stopped")


if __name__ == "__main__":
    run_forever()
