"""API acceptance tests, driven through the async path.

POST /runs returns 202 with a pending run; a worker drains the step queue. These
tests post, drain the queue, then read back the finished run. Exercises the real
message-driven flow while keeping the original correctness assertions.
"""
from relay.worker import drain


def _create(client, message, **kw):
    """Post a run, drain the queue to completion, and return the finished run."""
    body = {"input": {"message": message, **kw}}
    r = client.post("/runs", json=body)
    assert r.status_code == 202, r.text
    accepted = r.json()
    assert accepted["status"] == "pending"
    assert accepted["steps"] == []  # nothing has run yet; it is queued

    drain()
    return client.get(f"/runs/{accepted['id']}").json()


def test_health(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_run_completes_with_all_steps(client):
    run = _create(client, "I was charged twice, please refund order #A1B2C3.")

    assert run["status"] == "completed"
    assert run["started_at"] and run["finished_at"]

    steps = run["steps"]
    assert [s["name"] for s in steps] == ["parse", "classify", "summarize", "validate"]
    assert all(s["status"] == "completed" for s in steps)
    # Every step is independently observable: timing + token usage persisted.
    assert all(s["duration_ms"] is not None for s in steps)
    assert all(s["attempts"] == 1 for s in steps)


def test_classification_and_field_extraction(client):
    run = _create(client, "I was charged twice, please refund order #A1B2C3.")
    by_name = {s["name"]: s for s in run["steps"]}

    assert by_name["parse"]["output"]["order_id"] == "A1B2C3"
    assert by_name["classify"]["output"]["category"] == "billing"
    assert run["output"]["category"] == "billing"


def test_policy_gate_flags_forbidden_refund_promise(client):
    # Billing + refund triggers the tempting draft, which the validator must catch.
    run = _create(client, "Please refund me, I want my money back.")

    assert run["output"]["policy_ok"] is False
    assert any("24 hours" in v for v in run["output"]["violations"])


def test_clean_ticket_passes_policy(client):
    run = _create(client, "Could you add a dark mode feature? Would love that.")

    assert run["output"]["category"] == "feature"
    assert run["output"]["policy_ok"] is True
    assert run["output"]["violations"] == []


def test_get_and_list_runs(client):
    created = _create(client, "App crashes on startup, throws an exception.")
    run_id = created["id"]

    got = client.get(f"/runs/{run_id}")
    assert got.status_code == 200
    assert got.json()["output"]["category"] == "bug"

    listed = client.get("/runs").json()
    assert any(r["id"] == run_id for r in listed)


def test_unknown_run_returns_404(client):
    r = client.get("/runs/00000000-0000-0000-0000-000000000000")
    assert r.status_code == 404
