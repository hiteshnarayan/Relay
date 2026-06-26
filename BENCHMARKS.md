# Relay benchmarks

Synchronous baseline vs durable async execution on the support-triage workload
(`parse → classify → summarize → validate`).

---

## Honesty statement

This is a **synthetic** benchmark, run on one machine. Not production traffic.

- **`LLM_MODE=mock`** - deterministic and free; per-call latency is *injected*
  (`LLM_MOCK_LATENCY_MS=300`) to model a realistic round-trip. Labeled synthetic
  everywhere.
- **Numbers come from persisted rows** - run timestamps (`created_at → finished_at`)
  and the `llm_calls` idempotency cache. Nothing is hand-written.
- **Reproduce locally** - harness is `relay/bench.py`:

```bash
DATABASE_URL="sqlite+pysqlite:///relay_bench.db" \
LLM_MODE=mock QUEUE_MODE=memory \
.venv/bin/python -m relay.bench --runs 50 --workers 8 --latency-ms 300
```

---

## Main result

**Config:** 50 runs · 8 async workers · 300 ms/step synthetic latency

| Metric | Sync | Async | Notes |
| --- | ---: | ---: | --- |
| Workers | 1 | 8 | |
| Wall clock (s) | 61.71 | 7.81 | **7.9× faster** |
| Throughput (runs/s) | 0.81 | 6.41 | **7.9×** |
| Client accept latency (ms) | 1232.6 | 0.01 | Caller unblocks immediately |
| Billed LLM calls | 200 | 200 | No double-billing |
| Tokens in | 15,465 | 15,465 | Identical |
| Completed / failed | 50 / 0 | 50 / 0 | |

### Accept latency (1232 ms → 0.01 ms)

In the sync design the HTTP caller is blocked for the entire four-step chain. In Relay
the caller blocks only long enough to persist the run and enqueue step 0 (returns
`202`); workers drive the rest. This is independent of worker count.

### Throughput (0.81 → 6.41 runs/s)

Sync clears runs one at a time. Async fans the same work across workers pulling
independent step messages. Scales with `worker_desired_count` (the Terraform throughput
knob).

### The honest tradeoff

Per-run end-to-end latency (`created → finished`) is **higher** in the async run here:
p50 ≈ 6.9 s, p95 ≈ 7.8 s vs ~1.2 s sync. Expected: all 50 runs are submitted in a
burst, so most wait in the queue while sync measures a single unqueued run.

Under steady arrival (≤ 8 concurrent), async per-run latency approaches the sync
single-run time while keeping instant accept and higher throughput ceiling. Async trades
worst-case queued latency for immediate acceptance, crash-durability, and horizontal
throughput. Not a free per-run speedup.

### Cost / idempotency

`billed_llm_calls` comes from the `llm_calls` cache. **200 in both scenarios**
(50 runs × 4 steps). The durable path adds queueing and redelivery but, with
idempotency, never an extra billable call.

---

## Chaos receipt

Harness: `relay/chaos.py` → `chaos-results.json`

Speed is not the point. *Correctness under failure* is. The harness submits 200 runs and,
at every message, randomly injects one of three faults:

1. Worker died **before** processing (SQS redelivers)
2. Worker **billed + cached, then died mid-flight** (redelivery must reuse cache)
3. **Duplicate delivery** of an already-completed step

**Receipt:** `duplicate_billable_calls` must be **0**. The model is billed exactly once
per logical step no matter how many faults hit it.

```jsonc
// 200 runs, crash_prob 0.4, seed 7
{
  "runs_submitted":           200,
  "crashes_injected":         817,
  "redeliveries_injected":   1051,
  "runs_completed":           200,
  "runs_failed":                0,
  "billed_llm_calls":         800,
  "duplicate_billable_calls":   0,
  "passed":                  true
}
```

**817 crashes + 1051 redeliveries → 0 double-billing, 0 lost runs.**

```bash
.venv/bin/python -m relay.chaos --runs 200 --crash-prob 0.4 --seed 7 --out chaos-results.json
```

---

## Worker scaling

Command: `relay/bench.py --sweep`

Same 50 runs, 300 ms/step, async path at increasing worker counts.

| Workers | Wall (s) | Throughput (rps) | p50 e2e (s) | p95 e2e (s) | Speedup |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 62.1 | 0.81 | 54.3 | 61.4 | 1.0× |
| 4 | 15.6 | 3.20 | 13.7 | 15.6 | 4.0× |
| 8 | 7.9 | 6.29 | 7.0 | 7.9 | 7.8× |
| 16 | 5.3 | 9.35 | 3.8 | 4.1 | 11.5× |

Throughput scales near-linearly to 8 workers, then sublinearly at 16 (11.5× vs ideal
16×). GIL and SQLite serialized writes are the local ceiling; production uses Postgres.
Per-run latency falls as workers absorb the burst (p95: 61 s → 4 s). Billed
calls stay at 200 regardless of concurrency.

```bash
.venv/bin/python -m relay.bench --runs 50 --sweep "1,4,8,16" --latency-ms 300
```
