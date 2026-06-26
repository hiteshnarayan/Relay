"""Chaos: under heavy redelivery and mid-flight crashes, the model is still billed
exactly once per logical step and every run completes. This is the durability receipt."""
import pytest

from relay import db as relay_db
from relay.chaos import run_chaos
from relay.pipeline import STEPS
from relay.queue import get_queue


@pytest.fixture
def schema():
    relay_db.Base.metadata.create_all(relay_db.engine)
    get_queue().purge()
    yield
    relay_db.Base.metadata.drop_all(relay_db.engine)
    get_queue().purge()


def test_no_double_billing_under_chaos(schema):
    n = 40
    res = run_chaos(n, crash_prob=0.5, seed=7)

    # Faults were actually injected (otherwise the test proves nothing).
    assert res.crashes_injected > 0
    assert res.redeliveries_injected > 0

    # The invariant: every run finished, and billing never exceeded the minimum.
    assert res.runs_completed == n
    assert res.runs_failed == 0
    assert res.billed_llm_calls == n * len(STEPS)
    assert res.duplicate_billable_calls == 0
    assert res.passed
