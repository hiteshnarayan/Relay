"""Step execution: the durable state machine, one step per call.

`execute_step(db, run, seq)` runs exactly one step and persists every transition. It
rebuilds the workflow context from the run's persisted prior outputs, not from in-memory
state. That is what makes a run resumable: any worker can pick up the next step with
nothing but the database.

Driven one step at a time off SQS (relay.worker). `execute_run` keeps the synchronous
full-walk available (benchmark baseline / direct use) by looping over the same per-step
primitive.
"""
import time

from sqlalchemy.orm import Session

from .idempotency import cached_invoke
from .models import Run, RunStatus, Step, StepStatus, utcnow
from .pipeline import STEPS


def execute_step(db: Session, run: Run, seq: int) -> bool:
    """Execute step `seq` of `run`. Returns True if a further step should follow.

    Safe under at-least-once delivery: an already-completed step is treated as a
    no-op (a redelivered message just advances the run), so it never re-bills.
    """
    name = STEPS[seq]
    existing = next((s for s in run.steps if s.seq == seq), None)
    if existing is not None and existing.status == StepStatus.completed:
        if seq + 1 < len(STEPS):
            return True
        _finalize_run(db, run)  # last step already done; close out the run
        return False

    if seq == 0 and run.status != RunStatus.running:
        run.status = RunStatus.running
        run.started_at = run.started_at or utcnow()
        db.commit()

    ctx = _load_context(db, run)

    step = existing
    if step is None:
        step = Step(seq=seq, name=name)
        run.steps.append(step)  # keep the loaded collection in sync within this session
    step.status = StepStatus.running
    step.started_at = utcnow()
    step.attempts = (step.attempts or 0) + 1
    db.commit()

    started = time.perf_counter()
    try:
        # Idempotent at the LLM-call level: a redelivered or retried step reuses the
        # persisted completion instead of paying for the model again.
        result, _cached = cached_invoke(db, run.id, seq, name, ctx)
    except Exception as exc:  # step failure stops the run; state is preserved
        step.status = StepStatus.failed
        step.error = f"{type(exc).__name__}: {exc}"
        step.finished_at = utcnow()
        step.duration_ms = int((time.perf_counter() - started) * 1000)
        run.status = RunStatus.failed
        run.error = f"step '{name}' failed: {step.error}"
        run.finished_at = utcnow()
        db.commit()
        return False

    ctx[name] = result.data
    step.output = result.data
    step.model = result.model
    step.tokens_in = result.tokens_in
    step.tokens_out = result.tokens_out
    step.status = StepStatus.completed
    step.finished_at = utcnow()
    step.duration_ms = int((time.perf_counter() - started) * 1000)
    db.commit()

    if seq + 1 < len(STEPS):
        return True

    _finalize_run(db, run)
    return False


def execute_run(db: Session, run: Run) -> Run:
    """Run every step to completion (or first failure) in-process. This is the sync
    baseline. The async path (relay.worker) drives the same per-step primitive."""
    for seq in range(len(STEPS)):
        has_next = execute_step(db, run, seq)
        if run.status == RunStatus.failed or not has_next:
            break
    return run


def _finalize_run(db: Session, run: Run) -> None:
    """Assemble the run output and mark it completed. Idempotent: a redelivered last
    step recovers a run that crashed between the final step commit and this one."""
    if run.status == RunStatus.completed:
        return
    run.output = _assemble_output(_load_context(db, run))
    run.status = RunStatus.completed
    run.finished_at = utcnow()
    db.commit()


def _load_context(db: Session, run: Run) -> dict:
    """Reconstruct the shared step context from persisted outputs."""
    ctx: dict = {"input": run.input}
    for s in run.steps:  # relationship is ordered by seq
        if s.status == StepStatus.completed and s.output is not None:
            ctx[s.name] = s.output
    return ctx


def _assemble_output(ctx: dict) -> dict:
    """Final run result: a flat view of what the workflow produced."""
    validate = ctx.get("validate", {})
    return {
        "category": ctx.get("classify", {}).get("category"),
        "summary": ctx.get("summarize", {}).get("summary"),
        "draft_reply": ctx.get("summarize", {}).get("draft_reply"),
        "policy_ok": validate.get("policy_ok"),
        "violations": validate.get("violations", []),
    }
