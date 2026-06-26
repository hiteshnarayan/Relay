"""Benchmarks: synchronous baseline vs durable async execution.

The claim Relay makes is architectural, so the benchmark measures the two things the
architecture actually changes:

  * client-perceived latency: how long the caller is blocked. Sync holds the request
    open for the whole parse→classify→summarize→validate chain; async returns the
    instant step 0 is enqueued and lets workers drive the rest.
  * throughput under concurrency: sync clears runs one at a time; async fans the same
    work across W workers pulling independent step messages off the queue.

Honesty rules (see BENCHMARKS.md): everything here is a *synthetic* workload. In mock
mode per-call latency is injected via LLM_MOCK_LATENCY_MS. The latencies, throughput,
billed-call counts and token totals are all computed from real persisted rows (run
timestamps, the llm_calls cache), not hand-written numbers.

Run it:
    DATABASE_URL=sqlite+pysqlite:///relay_bench.db LLM_MODE=mock \\
        .venv/bin/python -m relay.bench --runs 50 --workers 8 --latency-ms 300
"""
from __future__ import annotations

import argparse
import json
import threading
import time
import uuid
from dataclasses import asdict, dataclass

from sqlalchemy import func, select

from .config import get_settings
from .db import SessionLocal, init_db
from .executor import execute_run
from .models import LLMCall, Run, RunStatus
from .pipeline import STEPS
from .worker import enqueue_step, handle_message
from .queue import get_queue

# A small deterministic corpus spanning every category the classifier knows about, so
# a run exercises the real branches (billing/refund hits the policy gate, etc.).
_CORPUS = [
    "I was charged twice, please refund order #A1B2C3.",
    "The export button crashes the app every time, this is broken.",
    "Would love a dark mode. Could you add it in a future release?",
    "Congratulations you won! Click here to claim your free money now.",
    "My invoice shows an overcharge on my subscription this month.",
    "The dashboard fails to load and throws an exception on login.",
]


def _ticket(i: int) -> dict:
    return {"message": _CORPUS[i % len(_CORPUS)]}


@dataclass
class Report:
    scenario: str
    runs: int
    workers: int
    wall_clock_s: float
    throughput_rps: float
    accept_latency_ms_mean: float  # how long the *caller* is blocked
    run_latency_ms_p50: float      # created → finished, from persisted timestamps
    run_latency_ms_p95: float
    run_latency_ms_mean: float
    billed_llm_calls: int          # rows in the idempotency cache (source of truth)
    tokens_in: int
    tokens_out: int
    completed: int
    failed: int


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, round((pct / 100) * (len(ordered) - 1))))
    return ordered[k]


def _spend(run_ids: list[uuid.UUID]) -> tuple[int, int, int]:
    """(billed calls, tokens_in, tokens_out) for a batch, from the llm_calls cache."""
    db = SessionLocal()
    try:
        row = db.execute(
            select(
                func.count(),
                func.coalesce(func.sum(LLMCall.tokens_in), 0),
                func.coalesce(func.sum(LLMCall.tokens_out), 0),
            ).where(LLMCall.run_id.in_(run_ids))
        ).one()
        return int(row[0]), int(row[1]), int(row[2])
    finally:
        db.close()


def _latencies(run_ids: list[uuid.UUID]) -> tuple[list[float], int, int]:
    """Per-run wall latency (ms) from persisted created→finished, plus terminal counts."""
    db = SessionLocal()
    try:
        runs = db.scalars(select(Run).where(Run.id.in_(run_ids))).all()
        lat = [
            (r.finished_at - r.created_at).total_seconds() * 1000
            for r in runs
            if r.finished_at is not None
        ]
        completed = sum(1 for r in runs if r.status == RunStatus.completed)
        failed = sum(1 for r in runs if r.status == RunStatus.failed)
        return lat, completed, failed
    finally:
        db.close()


def _report(scenario: str, run_ids: list[uuid.UUID], wall: float,
            workers: int, accept_ms: list[float]) -> Report:
    lat, completed, failed = _latencies(run_ids)
    calls, tin, tout = _spend(run_ids)
    n = len(run_ids)
    return Report(
        scenario=scenario,
        runs=n,
        workers=workers,
        wall_clock_s=round(wall, 4),
        throughput_rps=round(n / wall, 2) if wall > 0 else 0.0,
        accept_latency_ms_mean=round(sum(accept_ms) / len(accept_ms), 2) if accept_ms else 0.0,
        run_latency_ms_p50=round(_percentile(lat, 50), 2),
        run_latency_ms_p95=round(_percentile(lat, 95), 2),
        run_latency_ms_mean=round(sum(lat) / len(lat), 2) if lat else 0.0,
        billed_llm_calls=calls,
        tokens_in=tin,
        tokens_out=tout,
        completed=completed,
        failed=failed,
    )


def run_sync(n: int) -> Report:
    """Baseline: the caller is blocked for the entire pipeline, one run at a time."""
    run_ids: list[uuid.UUID] = []
    accept_ms: list[float] = []
    wall0 = time.perf_counter()
    for i in range(n):
        db = SessionLocal()
        try:
            run = Run(workload="bench-sync", input=_ticket(i))
            db.add(run)
            db.commit()
            db.refresh(run)
            run_ids.append(run.id)
            t0 = time.perf_counter()
            execute_run(db, run)  # blocks until the whole chain is done
            accept_ms.append((time.perf_counter() - t0) * 1000)
        finally:
            db.close()
    wall = time.perf_counter() - wall0
    return _report("sync", run_ids, wall, workers=1, accept_ms=accept_ms)


def run_async(n: int, workers: int) -> Report:
    """Durable path: enqueue step 0 (all the caller waits for), then W workers drain."""
    q = get_queue()
    run_ids: list[uuid.UUID] = []
    accept_ms: list[float] = []

    wall0 = time.perf_counter()
    for i in range(n):
        db = SessionLocal()
        try:
            run = Run(workload="bench-async", input=_ticket(i))
            db.add(run)
            db.commit()
            db.refresh(run)
            run_ids.append(run.id)
            t0 = time.perf_counter()
            enqueue_step(run.id, 0)  # the only thing the caller blocks on
            accept_ms.append((time.perf_counter() - t0) * 1000)
        finally:
            db.close()

    # Happy-path mock: every run emits exactly len(STEPS) messages. Workers stop once
    # that many have been handled (with a wall-clock safety net). No busy-wait race.
    expected = n * len(STEPS)
    handled = 0
    lock = threading.Lock()
    deadline = wall0 + 600  # safety net; mock is deterministic

    def worker() -> None:
        nonlocal handled
        while True:
            with lock:
                if handled >= expected:
                    return
            if time.perf_counter() > deadline:
                return
            msgs = q.receive(max_messages=1, wait_seconds=0)
            if not msgs:
                time.sleep(0.0005)
                continue
            for m in msgs:
                db = SessionLocal()
                try:
                    handle_message(db, json.loads(m.body))  # chains the next step
                finally:
                    db.close()
                q.delete(m.receipt_handle)
                with lock:
                    handled += 1

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    wall = time.perf_counter() - wall0
    return _report("async", run_ids, wall, workers=workers, accept_ms=accept_ms)


def _print_table(reports: list[Report], assumptions: dict) -> None:
    print("\nRelay benchmark - synchronous baseline vs durable async execution")
    print("=" * 72)
    for k, v in assumptions.items():
        print(f"  {k:<22} {v}")
    print("-" * 72)
    rows = [
        ("scenario", lambda r: r.scenario),
        ("runs", lambda r: r.runs),
        ("workers", lambda r: r.workers),
        ("wall_clock_s", lambda r: r.wall_clock_s),
        ("throughput_rps", lambda r: r.throughput_rps),
        ("accept_latency_ms", lambda r: r.accept_latency_ms_mean),
        ("run_lat_p50_ms", lambda r: r.run_latency_ms_p50),
        ("run_lat_p95_ms", lambda r: r.run_latency_ms_p95),
        ("billed_llm_calls", lambda r: r.billed_llm_calls),
        ("tokens_in", lambda r: r.tokens_in),
        ("completed", lambda r: r.completed),
        ("failed", lambda r: r.failed),
    ]
    label_w = max(len(lbl) for lbl, _ in rows)
    head = f"  {'metric':<{label_w}}" + "".join(f"{r.scenario:>16}" for r in reports)
    print(head)
    for lbl, fn in rows[1:]:
        line = f"  {lbl:<{label_w}}" + "".join(f"{str(fn(r)):>16}" for r in reports)
        print(line)
    print("-" * 72)
    if len(reports) == 2:
        sync, asyncr = reports
        if asyncr.accept_latency_ms_mean > 0:
            speedup = sync.accept_latency_ms_mean / asyncr.accept_latency_ms_mean
            print(f"  client-perceived accept latency: async is {speedup:.0f}x faster "
                  f"({sync.accept_latency_ms_mean:.1f}ms → {asyncr.accept_latency_ms_mean:.2f}ms)")
        if asyncr.wall_clock_s > 0:
            tput = asyncr.throughput_rps / sync.throughput_rps if sync.throughput_rps else 0
            print(f"  throughput at {asyncr.workers} workers: {tput:.1f}x sync "
                  f"({sync.throughput_rps} → {asyncr.throughput_rps} runs/s)")
        print(f"  billed LLM calls identical ({sync.billed_llm_calls} vs "
              f"{asyncr.billed_llm_calls}) - async buys latency, not extra spend")
    print("=" * 72 + "\n")


def _assumptions(settings) -> dict:
    return {
        "llm_mode": settings.llm_mode,
        "synthetic_latency_ms": settings.llm_mock_latency_ms,
        "database_url": settings.database_url.split("://")[0] + "://…",
        "queue_mode": settings.queue_mode,
        "steps_per_run": len(STEPS),
    }


def _print_sweep(reports: list[Report], assumptions: dict) -> None:
    print("\nRelay benchmark - async worker scaling")
    print("=" * 72)
    for k, v in assumptions.items():
        print(f"  {k:<22} {v}")
    print("-" * 72)
    print(f"  {'workers':>8}{'wall_s':>10}{'rps':>10}{'p50_ms':>12}{'p95_ms':>12}{'billed':>10}")
    base = reports[0].throughput_rps or 1
    for r in reports:
        print(f"  {r.workers:>8}{r.wall_clock_s:>10}{r.throughput_rps:>10}"
              f"{r.run_latency_ms_p50:>12}{r.run_latency_ms_p95:>12}{r.billed_llm_calls:>10}"
              f"   ({r.throughput_rps / base:.1f}x)")
    print("=" * 72 + "\n")


def main() -> None:
    p = argparse.ArgumentParser(description="Relay sync-vs-async benchmark (synthetic).")
    p.add_argument("--runs", type=int, default=50, help="number of runs per scenario")
    p.add_argument("--workers", type=int, default=8, help="async worker concurrency")
    p.add_argument("--latency-ms", type=int, default=None,
                   help="synthetic per-LLM-call latency (overrides LLM_MOCK_LATENCY_MS)")
    p.add_argument("--sweep", type=str, default=None,
                   help="async-only worker scaling sweep, e.g. '1,4,8,16'")
    p.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = p.parse_args()

    settings = get_settings()
    if args.latency_ms is not None:
        settings.llm_mock_latency_ms = args.latency_ms  # cached singleton; llm reads it

    init_db()
    get_queue().purge()

    if args.sweep:
        workers = [int(w) for w in args.sweep.split(",")]
        reports = []
        for w in workers:
            get_queue().purge()
            reports.append(run_async(args.runs, w))
        assumptions = _assumptions(settings)
        if args.json:
            print(json.dumps({"assumptions": assumptions,
                              "reports": [asdict(r) for r in reports]}, indent=2))
        else:
            _print_sweep(reports, assumptions)
        return

    sync = run_sync(args.runs)
    asyncr = run_async(args.runs, args.workers)

    assumptions = _assumptions(settings)
    if args.json:
        print(json.dumps(
            {"assumptions": assumptions,
             "reports": [asdict(sync), asdict(asyncr)]},
            indent=2,
        ))
    else:
        _print_table([sync, asyncr], assumptions)


if __name__ == "__main__":
    main()
