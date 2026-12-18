import os

import pytest
from sqlalchemy.orm import Session

from grid_ingest.db import engine


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    """Record retry waits instead of sleeping."""
    waits = []
    monkeypatch.setattr("tenacity.nap.time.sleep", waits.append)
    return waits


@pytest.fixture
def session():
    """A session whose work, commits included, is rolled back after the test."""
    if not os.getenv("RUN_DB_TESTS"):
        pytest.skip("needs Postgres; set RUN_DB_TESTS=1")
    with engine.connect() as conn:
        transaction = conn.begin()
        with Session(conn, join_transaction_mode="create_savepoint") as session:
            yield session
        transaction.rollback()
