"""LLM-call-level idempotency.

The invariant: the model is billed *exactly once per logical step*, no matter how
many times a step message is redelivered, including a step left mid-flight by a
crash. We prove it by spying on the one billable call (`relay.llm.invoke`) and by
counting rows in the idempotency cache, which is the source of truth for spend.
"""
import uuid

import pytest
from sqlalchemy import func, select

from relay import llm
from relay.db import SessionLocal
from relay.models import LLMCall, Run, RunStatus, StepStatus
from relay.worker import drain, enqueue_step

REFUND = "I was charged twice, please refund order #A1B2C3."


@pytest.fixture
def bill_spy(monkeypatch):
    """Count real (billed) model invocations; cache hits must not increment it."""
    calls = []
    real = llm.invoke

    def counting(step, payload):
        calls.append(step)
        return real(step, payload)

    monkeypatch.setattr(llm, "invoke", counting)
    return calls


def _post(client, message=REFUND):
    r = client.post("/runs", json={"input": {"message": message}})
    assert r.status_code == 202, r.text
    return uuid.UUID(r.json()["id"])


def _llm_call_count(db):
    return db.scalar(select(func.count()).select_from(LLMCall))


def test_one_billed_call_per_step(client, bill_spy):
    run_id = _post(client)
    drain()

    # Four steps → four billed calls → four cache rows, each with usage recorded.
    assert bill_spy == ["parse", "classify", "summarize", "validate"]
    db = SessionLocal()
    try:
        assert _llm_call_count(db) == 4
        rows = db.scalars(select(LLMCall).where(LLMCall.run_id == run_id)).all()
        assert {r.step_seq for r in rows} == {0, 1, 2, 3}
        assert all(r.tokens_in > 0 and r.tokens_out > 0 for r in rows)
    finally:
        db.close()


def test_redelivered_completed_run_never_rebills(client, bill_spy):
    run_id = _post(client)
    drain()
    assert len(bill_spy) == 4

    # Replay every step message against the now-completed run.
    for seq in range(4):
        enqueue_step(run_id, seq)
    drain()

    # No new billing and no new cache rows: the redelivery was a pure no-op.
    assert len(bill_spy) == 4
    db = SessionLocal()
    try:
        assert _llm_call_count(db) == 4
        assert db.get(Run, run_id).status == RunStatus.completed
    finally:
        db.close()


def test_midflight_redelivery_reuses_cache(client, bill_spy):
    """A worker that cached step 0's result but crashed before committing the step
    row leaves the step `running`. The redelivery must reuse the cached completion
    instead of paying the model again."""
    run_id = _post(client)
    drain()
    assert len(bill_spy) == 4

    # Simulate the crash window: step 0 ran (and cached) but its row never finalized.
    db = SessionLocal()
    try:
        run = db.get(Run, run_id)
        step0 = next(s for s in run.steps if s.seq == 0)
        step0.status = StepStatus.running
        step0.output = None
        run.status = RunStatus.running
        run.output = None
        db.commit()
    finally:
        db.close()

    enqueue_step(run_id, 0)  # message reappears on the queue
    drain()

    # Step 0 re-ran from the cache (no new bill), and the run finishes correctly.
    assert len(bill_spy) == 4
    db = SessionLocal()
    try:
        assert _llm_call_count(db) == 4  # still one row per logical call
        run = db.get(Run, run_id)
        assert run.status == RunStatus.completed
        assert run.output["category"] == "billing"
        step0 = next(s for s in run.steps if s.seq == 0)
        assert step0.output["order_id"] == "A1B2C3"  # restored from cache
    finally:
        db.close()
