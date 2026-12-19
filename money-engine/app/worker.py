"""24/7 worker: scheduling, task execution, retries, recovery, heartbeat.

Run with `python -m app.worker`. Several workers can run against PostgreSQL;
tasks are claimed with SELECT ... FOR UPDATE SKIP LOCKED.
"""
from __future__ import annotations

import logging
import signal
import threading
import traceback
from datetime import timedelta

from sqlalchemy import select

from app import config
from app.agents import builder, ceo, operations, research
from app.core import get_state, notify
from app.db import engine, init_engine, session_scope
from app.models import Agent, Task, now
from app.safety import ApprovalRequired, KillSwitchActive, LimitExceeded

log = logging.getLogger("money_engine.worker")

HANDLERS = {
    "find_opportunities": research.run,
    "launch_business": builder.run,
    "create_content": operations.marketing,
    "run_pipeline": operations.sales,
    "answer_inquiries": operations.support,
    "sync_finance": operations.finance,
    "evaluate_network": ceo.evaluate,
}
STALE_AFTER = timedelta(minutes=30)


def recover_stale(s) -> int:
    """Failure recovery: tasks left 'running' by a crashed worker go back to the queue."""
    stale = s.scalars(select(Task).where(Task.status == "running", Task.updated_at < now() - STALE_AFTER)).all()
    for t in stale:
        t.status, t.last_error = "pending", (t.last_error or "") + " | recovered after worker crash"
    return len(stale)


def claim(s) -> Task | None:
    q = (select(Task).where(Task.status == "pending", Task.run_after <= now())
         .order_by(Task.run_after, Task.id).limit(1))
    if engine().dialect.name == "postgresql":
        q = q.with_for_update(skip_locked=True)
    t = s.scalar(q)
    if t:
        t.status, t.attempts = "running", t.attempts + 1
    return t


def execute(task_id: int) -> str:
    """Run one task in its own transaction. Returns the final status."""
    with session_scope() as s:
        t = s.get(Task, task_id)
        agent = s.get(Agent, t.agent_id) if t.agent_id else None
        if agent is not None and agent.status != "active":
            t.status, t.last_error = "cancelled", f"agent {agent.status}"
            return t.status
    try:
        with session_scope() as s:
            t = s.get(Task, task_id)
            agent = s.get(Agent, t.agent_id) if t.agent_id else None
            if get_state(s).kill_switch:
                raise KillSwitchActive("kill switch")
            result = HANDLERS[t.kind](s, agent, t)
            t.status, t.result, t.last_error = "done", result, None
            if agent:
                agent.consecutive_failures, agent.last_run_at = 0, now()
            return "done"
    except (ApprovalRequired, LimitExceeded, KillSwitchActive) as e:
        # Not a failure of the agent: wait and retry later without burning attempts.
        with session_scope() as s:
            t = s.get(Task, task_id)
            t.status, t.last_error = "pending", f"{type(e).__name__}: {e}"
            t.attempts = max(0, t.attempts - 1)
            t.run_after = now() + timedelta(minutes=5 if "busy right now" in str(e) else 30)
        return "deferred"
    except Exception as e:  # noqa: BLE001 — any handler error is retried with backoff
        log.error("task %s failed: %s", task_id, traceback.format_exc())
        with session_scope() as s:
            t = s.get(Task, task_id)
            t.last_error = f"{type(e).__name__}: {e}"[:2000]
            agent = s.get(Agent, t.agent_id) if t.agent_id else None
            if any(k in t.last_error for k in ("AuthenticationError", "invalid x-api-key", "401 Unauthorized", "API_KEY_INVALID", "API key not valid")):
                notify(s, "An API key was rejected (wrong or expired). Check the keys in your settings "
                          f"(.env or the host's environment variables) and restart. Detail: {t.last_error[:160]}",
                       "error")
            if t.attempts >= t.max_attempts:
                t.status = "failed"
                if agent:
                    agent.consecutive_failures += 1
                notify(s, f"Task #{t.id} {t.kind} failed permanently: {t.last_error[:200]}", "error")
            else:
                t.status, t.run_after = "pending", now() + timedelta(minutes=2 ** t.attempts)
            return t.status


def auto_start(s) -> None:
    """Create the first agent automatically (AUTO_START_BUDGET) once the AI key is available."""
    st = config.settings
    if st.auto_start_budget <= 0 or not st.llm_ready() or s.scalar(select(Agent.id).limit(1)):
        return
    from app.agents import factory

    a = factory.create_agent(s, name="root", budget=st.auto_start_budget)
    notify(s, f"Started first agent {a.uid} automatically with a ${st.auto_start_budget:.2f} budget.")


def tick(max_tasks: int = 10) -> dict:
    with session_scope() as s:
        st = get_state(s)
        st.worker_heartbeat, st.worker_cycles = now(), st.worker_cycles + 1
        if st.kill_switch:
            return {"kill_switch": True}
        recover_stale(s)
        auto_start(s)
        ceo.schedule(s)
    ran = []
    for _ in range(max_tasks):
        with session_scope() as s:
            t = claim(s)
            tid = t.id if t else None
        if tid is None:
            break
        ran.append((tid, execute(tid)))
    return {"ran": ran}


def run_forever(stop: threading.Event) -> None:
    log.info("worker started (mode=%s, llm=%s, sites=%s)", config.settings.mode, config.settings.llm_provider,
             config.settings.site_host)
    while not stop.is_set():
        try:
            log.info("tick %s", tick())
        except Exception:  # noqa: BLE001 — keep the loop alive; the service restart policy is the backstop
            log.error("tick crashed: %s", traceback.format_exc())
        stop.wait(config.settings.tick_seconds)


def start_in_background() -> threading.Event:
    """Run the worker loop inside another process (e.g. the web service), so one server does both."""
    stop = threading.Event()
    threading.Thread(target=run_forever, args=(stop,), name="money-engine-worker", daemon=True).start()
    return stop


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    init_engine()
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    run_forever(stop)


if __name__ == "__main__":
    main()
