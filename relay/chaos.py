"""Chaos harness: durability under at-least-once delivery and crashes.

The benchmark proves Relay is *fast*; this proves it is *correct under failure*,
which is the whole reason a durable execution engine exists. It submits N runs and then,
at every message, randomly injects one of three real-world faults:

  * redeliver-unprocessed: a worker received a step message and died before doing any
    work; SQS would redeliver it.
  * mid-flight crash: a worker billed + cached the LLM call, then died before finalizing
    the step row. The redelivery must reuse the cache, not pay again.
  * duplicate delivery: a completed step's message is delivered a second time.

The receipt is one number: **duplicate_billable_calls**. The model must be billed exactly
once per logical step no matter how many faults hit it, so billed calls must equal the
theoretical minimum (completed runs × steps). A broken idempotency layer would exceed it.

Everything is mock + in-process. No fabricated numbers, fully reproducible with --seed:
    .venv/bin/python -m relay.chaos --runs 200 --crash-prob 0.4 --seed 7 --out chaos-results.json
"""
from __future__ import annotations

import argparse
import json
import random
import uuid
from dataclasses import asdict, dataclass

from sqlalchemy import func, select

from . import llm
from .db import SessionLocal, init_db
from .executor import _load_context
from .idempotency import cached_invoke
from .models import LLMCall, Run, RunStatus
from .pipeline import STEPS
from .queue import get_queue
from .worker import enqueue_step, handle_message

_CORPUS = [
    "I was charged twice, please refund order #A1B2C3.",
    "The export button crashes the app every time, this is broken.",
    "Would love a dark mode. Could you add it in a future release?",
    "Congratulations you won! Click here to claim your free money now.",
]


@dataclass
class ChaosResult:
    runs_submitted: int
    crash_prob: float
    seed: int
    messages_processed: int
    crashes_injected: int
    redeliveries_injected: int
    runs_completed: int
    runs_failed: int
    billed_llm_calls: int        # real llm.invoke calls (spy)
    llm_call_rows: int           # idempotency-cache rows
    expected_billable: int       # runs_completed × steps; the theoretical minimum
    duplicate_billable_calls: int  # billed − expected; MUST be 0
    passed: bool


def _simulate_midflight(run_id: uuid.UUID, seq: int) -> bool:
    """A worker that billed+cached this step, then died before finalizing it. Returns
    True if it actually billed (the step wasn't already terminal/cached)."""
    db = SessionLocal()
    try:
        run = db.get(Run, run_id)
        if run is None or run.status in (RunStatus.completed, RunStatus.failed):
            return False
        ctx = _load_context(db, run)
        # cached_invoke is the persist-before-step boundary: this bills (or hits cache)
        # and commits the llm_calls row. We then "die", never writing the Step row.
        _result, cached = cached_invoke(db, run_id, seq, STEPS[seq], ctx)
        return not cached
    finally:
        db.close()


def run_chaos(n: int, crash_prob: float, seed: int) -> ChaosResult:
    rng = random.Random(seed)
    q = get_queue()

    # Spy on the one billable side-effect. idempotency.py calls llm.invoke as a module
    # attribute, so replacing it here is seen at call time.
    billed = {"n": 0}
    _real = llm.invoke

    def counting(step, payload):
        billed["n"] += 1
        return _real(step, payload)

    llm.invoke = counting
    try:
        run_ids: list[uuid.UUID] = []
        for i in range(n):
            db = SessionLocal()
            try:
                run = Run(workload="chaos", input={"message": _CORPUS[i % len(_CORPUS)]})
                db.add(run)
                db.commit()
                db.refresh(run)
                run_ids.append(run.id)
            finally:
                db.close()
            enqueue_step(run.id, 0)

        processed = crashes = redeliveries = 0
        max_iter = n * len(STEPS) * 50  # generous bound; faults add iterations
        iters = 0

        while iters < max_iter:
            iters += 1
            msgs = q.receive(max_messages=1, wait_seconds=0)
            if not msgs:
                break
            m = msgs[0]
            body = m.body

            if rng.random() < crash_prob:
                kind = rng.choice(["redeliver_unprocessed", "midflight", "duplicate"])
                payload = json.loads(body)
                if kind == "midflight":
                    _simulate_midflight(uuid.UUID(payload["run_id"]), int(payload["seq"]))
                enqueue_step(payload["run_id"], payload["seq"])  # SQS redelivers it
                crashes += 1
                redeliveries += 1
                q.delete(m.receipt_handle)
                continue

            db = SessionLocal()
            try:
                handle_message(db, json.loads(body))  # chains next step on success
            finally:
                db.close()
            q.delete(m.receipt_handle)
            processed += 1

            # Occasionally deliver the just-handled message a second time.
            if rng.random() < crash_prob / 2:
                enqueue_step(*_run_seq(body))
                redeliveries += 1

        return _finish(run_ids, billed["n"], crash_prob, seed,
                       processed, crashes, redeliveries)
    finally:
        llm.invoke = _real


def _run_seq(body: str) -> tuple[str, int]:
    p = json.loads(body)
    return p["run_id"], int(p["seq"])


def _finish(run_ids, billed, crash_prob, seed, processed, crashes, redeliveries) -> ChaosResult:
    db = SessionLocal()
    try:
        runs = db.scalars(select(Run).where(Run.id.in_(run_ids))).all()
        completed = sum(1 for r in runs if r.status == RunStatus.completed)
        failed = sum(1 for r in runs if r.status == RunStatus.failed)
        rows = int(db.execute(
            select(func.count()).select_from(LLMCall).where(LLMCall.run_id.in_(run_ids))
        ).scalar_one())
    finally:
        db.close()

    expected = completed * len(STEPS)
    duplicate = billed - expected
    return ChaosResult(
        runs_submitted=len(run_ids),
        crash_prob=crash_prob,
        seed=seed,
        messages_processed=processed,
        crashes_injected=crashes,
        redeliveries_injected=redeliveries,
        runs_completed=completed,
        runs_failed=failed,
        billed_llm_calls=billed,
        llm_call_rows=rows,
        expected_billable=expected,
        duplicate_billable_calls=duplicate,
        passed=(duplicate == 0 and failed == 0 and completed == len(run_ids)),
    )


def main() -> None:
    p = argparse.ArgumentParser(description="Relay chaos harness (redelivery + crashes).")
    p.add_argument("--runs", type=int, default=200)
    p.add_argument("--crash-prob", type=float, default=0.4)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--out", type=str, default=None, help="write chaos-results.json here")
    args = p.parse_args()

    init_db()
    get_queue().purge()
    result = run_chaos(args.runs, args.crash_prob, args.seed)
    blob = json.dumps(asdict(result), indent=2)

    if args.out:
        with open(args.out, "w") as f:
            f.write(blob + "\n")
    print(blob)
    print("\nPASS" if result.passed
          else "\nFAIL - idempotency or durability invariant violated")


if __name__ == "__main__":
    main()
