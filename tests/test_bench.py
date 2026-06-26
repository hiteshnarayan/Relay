"""The benchmark harness must produce internally consistent, honest numbers.

We don't assert on wall-clock (machine-dependent); we assert on the invariants the
report claims: every run completes, and async bills exactly as much as sync. The
durable path buys latency/throughput, never extra LLM spend.
"""
import pytest

from relay import db as relay_db
from relay.bench import run_async, run_sync
from relay.pipeline import STEPS
from relay.queue import get_queue


@pytest.fixture
def schema():
    relay_db.Base.metadata.create_all(relay_db.engine)
    get_queue().purge()
    yield
    relay_db.Base.metadata.drop_all(relay_db.engine)
    get_queue().purge()


def test_sync_and_async_agree_on_completion_and_spend(schema):
    n = 6
    sync = run_sync(n)
    asyncr = run_async(n, workers=4)

    # Both scenarios finish every run...
    assert sync.completed == n and sync.failed == 0
    assert asyncr.completed == n and asyncr.failed == 0

    # ...and each bills exactly one LLM call per step per run. No double-billing on
    # the async path, no savings on the sync one. Latency differs; spend does not.
    assert sync.billed_llm_calls == n * len(STEPS)
    assert asyncr.billed_llm_calls == n * len(STEPS)
    assert sync.tokens_in > 0 and asyncr.tokens_in > 0

    # The report exposes the headline metrics with sane shapes.
    assert sync.throughput_rps > 0 and asyncr.throughput_rps > 0
    assert sync.run_latency_ms_p95 >= sync.run_latency_ms_p50 >= 0
