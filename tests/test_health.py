import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from grid_ingest import api

client = TestClient(api.app)


def test_health_returns_503_when_database_is_down(monkeypatch):
    # Port 1 refuses connections, so this is a real connection failure.
    dead = create_engine(
        "postgresql+psycopg://grid:secret@127.0.0.1:1/grid", connect_args={"connect_timeout": 2}
    )
    monkeypatch.setattr(api, "engine", dead)

    response = client.get("/health")

    assert response.status_code == 503
    assert response.json() == {"detail": "database unavailable"}


@pytest.mark.skipif(not os.getenv("RUN_DB_TESTS"), reason="needs Postgres; set RUN_DB_TESTS=1")
def test_health_returns_ok_with_live_database():
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}
