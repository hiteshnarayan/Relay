# Relay

**A durable async execution engine for multi-step LLM workflows.** A small, self-owned
take on what Temporal, Hatchet, and Conductor solve: survive crashes, never double-bill
the model, and expose every step.

**Workload:** support-ticket triage (`parse → classify → summarize → validate`). The
runtime is the interesting part, not the tickets.

---

## The problem

Teams chain LLM calls behind a single sync HTTP handler. That breaks in production in
four predictable ways:

| Failure mode | Naive sync pipeline | Relay |
| --- | --- | --- |
| Worker crashes mid-run | Progress lost; restart from step 0 | Next step stays queued; prior output in Postgres → **resumes** |
| Queue redelivers a step | LLM call billed **again** | Idempotency cache → **billed at most once per step** |
| "It failed" | One opaque error | **Per-step status, timing, tokens, error** persisted |
| Caller waits | Blocked for the whole chain | `202` on enqueue → **caller unblocks immediately** |

## Architecture

```
            ┌─────────────┐   enqueue step 0      ┌──────────────┐
  client ──▶│  API (Fast  │ ────────────────────▶ │  SQS  steps  │
            │  API, 202)  │                       └──────┬───────┘
            └─────┬───────┘                   receive /  │ ▲ redeliver on
                  │ persist run               delete     ▼ │ crash; DLQ after N
                  ▼                                  ┌──────────────┐
            ┌─────────────┐  runs · steps · cache    │   Worker     │
            │  Postgres   │ ◀──────────────────────  │ one step →   │
            └─────────────┘   (durable state)        │ enqueue next │
                                                      └──────────────┘
```

The worker pulls **one step at a time**, executes it, persists the result, and enqueues
the next. If it crashes between steps, you lose nothing: the next step is still on the
queue and all prior output is already in Postgres.

## Results

Synthetic benchmarks and chaos receipts: **[BENCHMARKS.md](BENCHMARKS.md)** (`relay/bench.py`, `relay/chaos.py`).

Headline (50 runs · 8 workers · 300 ms/step mock latency): async **~7.9×** throughput vs sync, **identical billed LLM calls**, chaos run with **0** `duplicate_billable_calls` over 817 injected crashes + 1051 redeliveries (see `chaos-results.json`).

## Design

**Idempotency keyed by logical step identity** `(run, seq, name)`, not payload content.
During crash recovery a step's upstream context can shift, so content-addressing would
miss the cache and re-bill. The `llm_calls` row is the source of truth for spend,
persisted before the step row so even a step abandoned mid-flight is reused on
redelivery.

**Resumable by design.** The worker rebuilds context from persisted prior outputs, so
any worker can pick up the next step with nothing but the database.

**At-least-once tolerant.** Completed steps are no-ops on redelivery; run finalization
is idempotent and recovers a run stranded between the final-step commit and completion.

**Swappable backends.** LLM (`mock`/`live`) and queue (`memory`/`sqs`) sit behind
small interfaces, so tests and CI run with zero external infra.

## Stack

- FastAPI, SQLAlchemy 2.0, Python worker
- PostgreSQL (durable state)
- SQS / ElasticMQ (step queue)
- Docker Compose (local full stack)
- Terraform + ECS Fargate (AWS deploy)
- Live LLM provider in `live` mode (Claude, OpenAI, Gemini, …)

## Run it

**Local (in-process queue + worker, mock LLM):**

```bash
pip install -r requirements.txt
INLINE_WORKER=1 uvicorn relay.main:app
```

```bash
curl -X POST localhost:8000/runs \
  -H 'content-type: application/json' \
  -d '{"input":{"message":"I was charged twice, please refund order #A1B2C3."}}'

curl localhost:8000/runs/<id>   # poll per-step progress
```

**Full stack (Postgres + SQS + api + worker):**

```bash
docker compose up
```

**Tests (SQLite + mock, no infra):**

```bash
.venv/bin/python -m pytest -q .
```

## Deploy (AWS)

`deploy/terraform/` provisions ECS Fargate (api + worker), SQS with a dead-letter queue,
private RDS Postgres, secrets in SSM, and least-privilege IAM.

See **[deploy/terraform/README.md](deploy/terraform/README.md)**

**16 tests green.**
