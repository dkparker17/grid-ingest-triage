from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from grid_ingest import api
from grid_ingest.config import settings
from grid_ingest.ingest import start_run
from grid_ingest.models import Error, GridHourly, IngestRun

START = datetime(2000, 1, 1, tzinfo=UTC)


@pytest.fixture
def executed(monkeypatch):
    """Record background runs instead of calling EIA."""
    executed = []
    monkeypatch.setattr(api, "execute_in_background", executed.append)
    monkeypatch.setattr(settings, "eia_api_key", SecretStr("test"))
    return executed


@pytest.fixture
def client(session, executed):
    api.app.dependency_overrides[api.get_session] = lambda: session
    yield TestClient(api.app)
    api.app.dependency_overrides.clear()


@pytest.fixture
def run(session):
    run = IngestRun(window_start=START, window_end=START + timedelta(days=1), status="succeeded")
    session.add(run)
    session.commit()
    return run


def add_error(session, run, **fields):
    defaults = {"error_type": "outlier", "signature": "s", "region": "PJM", "detail": {}}
    error = Error(run_id=run.id, **{**defaults, **fields})
    session.add(error)
    session.commit()
    return error


def test_ingest_starts_a_run(client, executed):
    response = client.post("/ingest", json={"date": "2020-01-03"})

    assert response.status_code == 202
    body = response.json()
    assert (body["status"], executed) == ("running", [body["id"]])
    assert body["window_start"].startswith("2020-01-01T00:00")
    assert client.get("/runs?limit=1").json()[0]["id"] == body["id"]


def test_ingest_refuses_a_second_run(client, session, executed):
    start_run(session, START, START + timedelta(days=1))

    assert client.post("/ingest", json={}).status_code == 409
    assert executed == []


def test_ingest_needs_a_past_date(client):
    assert client.post("/ingest", json={"date": "2999-01-01"}).status_code == 422


def test_ingest_needs_a_json_body(client, executed):
    # What another website could send from a visitor's browser without permission.
    simple = client.post("/ingest", content="{}", headers={"Content-Type": "text/plain"})

    assert simple.status_code == client.post("/ingest").status_code == 422
    assert executed == []


def test_ingest_needs_a_key(client, monkeypatch):
    monkeypatch.setattr(settings, "eia_api_key", SecretStr(""))

    assert client.post("/ingest", json={}).status_code == 503


def test_errors_filters(client, session, run):
    high = add_error(session, run, severity="high", confidence=0.6)
    low = add_error(session, run, severity="low", region="MISO")

    def ids(query):
        return [e["id"] for e in client.get(f"/errors?run_id={run.id}&{query}").json()]

    assert ids("") == [low.id, high.id]
    assert ids("severity=high") == [high.id]
    assert ids("region=MISO") == [low.id]
    assert client.get(f"/errors?run_id={run.id}&severity=high").json()[0]["needs_review"] is True
    assert client.get("/errors?severity=huge").status_code == 422


def test_injected_errors_are_hidden_by_default(client, session, run):
    run.chaos = True
    add_error(session, run)

    assert client.get(f"/errors?run_id={run.id}").json() == []
    [error] = client.get(f"/errors?run_id={run.id}&include_injected=true").json()
    assert error["injected"] is True


def test_grid_groups_series_by_hour(client, session, run):
    for hour, series, value in [(0, "demand", 5.0), (0, "generation_gas", 3.0), (1, "demand", 6.0)]:
        session.add(
            GridHourly(
                region="ISO-NE",
                series=series,
                hour_utc=START + timedelta(hours=hour),
                value_mwh=value,
                run_id=run.id,
            )
        )
    session.commit()

    body = client.get("/grid/ISO-NE?start=2000-01-01&end=2000-01-01T01:00").json()

    assert [h["values_mwh"] for h in body["hours"]] == [{"demand": 5.0, "generation_gas": 3.0}]


@pytest.mark.parametrize(
    "path",
    [
        "/grid/TYPO",
        "/grid/PJM?start=2000-01-02&end=2000-01-01",
        "/grid/PJM?start=2000-01-01&end=2000-03-01",
    ],
)
def test_grid_refuses_bad_requests(client, path):
    assert client.get(path).status_code == 422
