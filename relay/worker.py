"""Async step worker.

Pulls one step message at a time, executes that step, and enqueues the next. The
loop that used to live inside a single request now spans many short-lived messages.
That is the durability win: a crash between steps loses nothing, because the next
step is a message still sitting on the queue and all prior output is in Postgres.

Run it as a standalone process:  python -m relay.worker
"""
from __future__ import annotations

import json
import logging
import time
import uuid

from sqlalchemy.orm import Session

from .config import get_settings
from .db import SessionLocal, init_db
from .executor import execute_step
from .models import Run, RunStatus
from .queue import get_queue

log = logging.getLogger("relay.worker")


def enqueue_step(run_id: uuid.UUID | str, seq: int) -> None:
    """Put a single (run, step) unit of work on the queue."""
    get_queue().send(json.dumps({"run_id": str(run_id), "seq": seq}))


def handle_message(db: Session, body: dict) -> None:
    """Process one step message. Idempotent under redelivery.

    Unexpected infra errors are allowed to propagate so the caller leaves the message
    on the queue for redelivery; a *step* failure is terminal and is recorded on the
    run (no exception), so its message is safely consumed.
    """
    run = db.get(Run, uuid.UUID(str(body["run_id"])))
    if run is None:
        log.warning("run %s not found; dropping message", body.get("run_id"))
        return
    if run.status in (RunStatus.completed, RunStatus.failed):
        log.info("run %s already %s; skipping redelivered step", run.id, run.status.value)
        return

    seq = int(body["seq"])
    has_next = execute_step(db, run, seq)
    if has_next:
        enqueue_step(run.id, seq + 1)


def drain(max_loops: int = 1000) -> int:
    """Process queued messages until the queue is empty. Used by tests and the
    synchronous-style local flow; returns the number of messages handled."""
    q = get_queue()
    handled = 0
    for _ in range(max_loops):
        msgs = q.receive(max_messages=10, wait_seconds=0)
        if not msgs:
            break
        for m in msgs:
            db = SessionLocal()
            try:
                handle_message(db, json.loads(m.body))
                q.delete(m.receipt_handle)
            finally:
                db.close()
            handled += 1
    return handled


def run_forever(stop=None) -> None:
    """Long-poll the queue and process steps until `stop` (an Event) is set."""
    s = get_settings()
    q = get_queue()
    log.info("worker started (queue_mode=%s)", s.queue_mode)
    while stop is None or not stop.is_set():
        msgs = q.receive(
            max_messages=s.worker_max_messages, wait_seconds=s.worker_wait_seconds
        )
        if not msgs:
            if s.queue_mode == "memory":
                time.sleep(0.05)  # no long-poll on the in-process queue
            continue
        for m in msgs:
            db = SessionLocal()
            try:
                handle_message(db, json.loads(m.body))
                q.delete(m.receipt_handle)
            except Exception:  # leave on queue for redelivery
                log.exception("error handling message; leaving for redelivery")
            finally:
                db.close()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    init_db()
    run_forever()


if __name__ == "__main__":
    main()
