"""Async step queue, per-step durability, and at-least-once safety.

These tests exercise the worker directly (separate DB sessions per message, like real
short-lived workers) to prove the run is driven by the queue and survives a crash
between steps with nothing lost.
"""
import json

from relay.db import SessionLocal
from relay.models import Run, RunStatus, StepStatus
from relay.queue import get_queue
from relay.worker import drain, enqueue_step, handle_message

REFUND = "I was charged twice, please refund order #A1B2C3."


def _post(client, message=REFUND):
    r = client.post("/runs", json={"input": {"message": message}})
    assert r.status_code == 202, r.text
    return r.json()["id"]


def test_post_enqueues_first_step_only(client):
    run_id = _post(client)
    q = get_queue()

    # Exactly one unit of work is queued: step 0. Nothing has executed yet.
    assert len(q) == 1
    assert json.loads(q.receive()[0].body) == {"run_id": run_id, "seq": 0}

    db = SessionLocal()
    try:
        run = db.get(Run, __import__("uuid").UUID(run_id))
        assert run.status == RunStatus.pending
        assert run.steps == []
    finally:
        db.close()


def _process_next(run_id):
    """Pull and handle exactly one message in its own session, like one worker poll."""
    q = get_queue()
    msgs = q.receive(max_messages=1)
    if not msgs:
        return False
    db = SessionLocal()
    try:
        handle_message(db, json.loads(msgs[0].body))
        q.delete(msgs[0].receipt_handle)
    finally:
        db.close()
    return True


def test_run_advances_one_step_per_message(client):
    import uuid

    run_id = uuid.UUID(_post(client))

    # Each message advances the run by exactly one persisted step, and each step
    # enqueues the next, so the run is genuinely driven by the queue.
    expected = ["parse", "classify", "summarize", "validate"]
    for i, name in enumerate(expected):
        assert _process_next(run_id) is True
        db = SessionLocal()
        try:
            run = db.get(Run, run_id)
            done = [s.name for s in run.steps if s.status == StepStatus.completed]
            assert done == expected[: i + 1]
            if i < len(expected) - 1:
                assert run.status == RunStatus.running  # still in flight
        finally:
            db.close()

    assert _process_next(run_id) is False  # queue drained
    db = SessionLocal()
    try:
        assert db.get(Run, run_id).status == RunStatus.completed
    finally:
        db.close()


def test_crash_between_steps_loses_no_progress(client):
    """Simulate a worker dying after step 0: prior output is durable and the next
    step is still queued, so a fresh worker resumes and the run completes."""
    import uuid

    run_id = uuid.UUID(_post(client))

    _process_next(run_id)  # step 0 (parse) runs; "crash" here, stop

    db = SessionLocal()
    try:
        run = db.get(Run, run_id)
        assert run.status == RunStatus.running
        assert [s.name for s in run.steps] == ["parse"]
        assert run.steps[0].output["order_id"] == "A1B2C3"  # durable, not in memory
    finally:
        db.close()
    assert len(get_queue()) == 1  # step 1 is waiting on the queue

    # A brand-new worker drains the rest with nothing but the DB + queue.
    drain()
    db = SessionLocal()
    try:
        run = db.get(Run, run_id)
        assert run.status == RunStatus.completed
        assert run.output["category"] == "billing"
    finally:
        db.close()


def test_redelivered_step_is_idempotent(client):
    """At-least-once delivery: replaying a step message must not re-run a completed
    step or change the result."""
    import uuid

    run_id = uuid.UUID(_post(client))
    drain()  # finish the run

    db = SessionLocal()
    try:
        run = db.get(Run, run_id)
        assert run.status == RunStatus.completed
        attempts_before = [s.attempts for s in run.steps]
    finally:
        db.close()

    # Replay every step message plus a terminal-run message; all must be no-ops.
    for seq in range(4):
        enqueue_step(run_id, seq)
    drain()

    db = SessionLocal()
    try:
        run = db.get(Run, run_id)
        assert run.status == RunStatus.completed
        assert [s.attempts for s in run.steps] == attempts_before  # never re-ran
        assert len(run.steps) == 4  # no duplicate step rows
    finally:
        db.close()
