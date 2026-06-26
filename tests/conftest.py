"""Test fixtures: SQLite-backed, mock LLM. Zero external infra required."""
import os
import tempfile

# A temp file (not :memory:) so every pooled connection sees the same schema.
# Must be set before relay.config / relay.db import binds the engine.
_DB_FD, _DB_PATH = tempfile.mkstemp(suffix=".db", prefix="relay_test_")
os.close(_DB_FD)
os.environ.setdefault("DATABASE_URL", f"sqlite+pysqlite:///{_DB_PATH}")
os.environ.setdefault("LLM_MODE", "mock")
os.environ.setdefault("QUEUE_MODE", "memory")

import pytest
from fastapi.testclient import TestClient

from relay import db as relay_db
from relay.api import app
from relay.queue import get_queue


@pytest.fixture
def client():
    relay_db.Base.metadata.create_all(relay_db.engine)
    get_queue().purge()  # process-wide singleton; clear leftover work between tests
    with TestClient(app) as c:
        yield c
    relay_db.Base.metadata.drop_all(relay_db.engine)
    get_queue().purge()


def pytest_sessionfinish(session, exitstatus):
    try:
        os.remove(_DB_PATH)
    except OSError:
        pass
