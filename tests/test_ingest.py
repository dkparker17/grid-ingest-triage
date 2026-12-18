import random
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import func, select

from grid_ingest import eia
from grid_ingest.chaos import SURVIVABLE, ChaosTransport
from grid_ingest.ingest import run_ingest
from grid_ingest.models import ApiCall, Error, GridHourly, IngestRun

# Long before EIA-930 data exists, so it never collides with real rows.
START = datetime(2000, 1, 1, tzinfo=UTC)
END = START + timedelta(days=1)


def fake_eia(value):
    """Answer each request with one hour per requested series."""

    def respond(request):
        params = request.url.params
        facet = "type" if "region-data" in request.url.path else "fueltype"
        rows = [
            {"period": params["start"], facet: code, "value": value}
            for code in params.get_list(f"facets[{facet}][]")
        ]
        return httpx.Response(200, json={"response": {"total": str(len(rows)), "data": rows}})

    respx.get(url__startswith=eia.BASE_URL).mock(side_effect=respond)


def ingest(session):
    with httpx.Client() as http:
        return run_ingest(session, http, "secret-key", START, END)


def stored(session):
    return session.scalar(select(func.count()).where(GridHourly.hour_utc == START))


@respx.mock
def test_rerun_adds_no_duplicates(session):
    fake_eia("100")
    first = ingest(session)
    second = ingest(session)

    # 7 regions x (demand + forecast + 6 fuels)
    assert (first.status, first.rows_upserted) == ("succeeded", 56)
    assert (second.status, second.rows_upserted) == ("succeeded", 0)
    assert stored(session) == 56
    assert session.scalar(select(func.count()).where(ApiCall.run_id == first.id)) == 21


@respx.mock
def test_changed_values_are_updated(session):
    fake_eia("100")
    ingest(session)
    fake_eia("250")
    second = ingest(session)

    assert second.rows_upserted == 56
    assert stored(session) == 56
    values = session.scalars(select(GridHourly.value_mwh).where(GridHourly.hour_utc == START))
    assert set(values) == {250.0}


@respx.mock
def test_empty_values_are_not_stored(session):
    fake_eia(None)

    assert ingest(session).rows_upserted == 0
    assert stored(session) == 0


def errors(session, run):
    return session.scalars(select(Error).where(Error.run_id == run.id)).all()


@respx.mock
def test_rejected_key_stops_the_run(session):
    respx.get(url__startswith=eia.BASE_URL).respond(403)

    with pytest.raises(eia.AuthError):
        ingest(session)

    run = session.scalars(select(IngestRun).order_by(IngestRun.id.desc())).first()
    assert run.status == "failed"
    assert run.failure_reason == "CAISO demand: HTTP 403, EIA rejected the API key"
    assert run.finished_at is not None
    assert session.scalar(select(func.count()).where(ApiCall.run_id == run.id)) == 1
    [error] = errors(session, run)
    assert (error.error_type, error.triage_status) == ("auth", "not_needed")


@respx.mock
def test_one_bad_region_does_not_stop_the_rest(session):
    respx.get(url__startswith=eia.BASE_URL, params={"facets[respondent][]": "MISO"}).respond(503)
    fake_eia("100")

    run = ingest(session)

    assert (run.status, run.rows_upserted) == ("partial", 48)
    saved = errors(session, run)
    assert len(saved) == 3
    # One shared signature, so one Claude call.
    assert {(e.region, e.signature, e.triage_status) for e in saved} == {
        ("MISO", "server_error:503:-", "pending")
    }
    assert saved[0].detail["attempts"] == 4
    assert session.get(ApiCall, saved[0].api_call_id).attempt == 4


@pytest.mark.parametrize("seed", range(5))
def test_chaos_run_survives_every_kind(session, seed):
    def respond(request):
        if request.url.params["facets[respondent][]"] == "TYPO":
            return httpx.Response(200, json={"response": {"total": "0", "data": []}})
        params = request.url.params
        facet = "type" if "region-data" in request.url.path else "fueltype"
        rows = [
            {"period": f"2000-01-01T{hour:02}", facet: code, "value": "100"}
            for hour in range(24)
            for code in params.get_list(f"facets[{facet}][]")
        ]
        page = rows[int(params["offset"]) :]
        return httpx.Response(200, json={"response": {"total": str(len(rows)), "data": page}})

    transport = ChaosTransport(SURVIVABLE, httpx.MockTransport(respond), random.Random(seed))
    with httpx.Client(transport=transport) as http:
        run = run_ingest(session, http, "secret-key", START, END, chaos=True)

    assert sorted(transport.injected) == sorted(SURVIVABLE)
    assert (run.status, run.chaos) == ("partial", True)
    # Retries and paging absorb the other four kinds.
    assert sorted(e.error_type for e in errors(session, run)) == [
        "empty_response",
        "malformed_response",
        "server_error",
    ]
    lost = {(e.region, e.detail["dataset"]) for e in errors(session, run)}
    expected = 7 * 8 * 24 - sum(24 * len(eia.DATASETS[d].series) for _, d in lost)
    assert run.rows_upserted == expected


def test_chaos_expired_key_stops_the_run(session):
    transport = ChaosTransport(
        ["expired_key"], httpx.MockTransport(lambda _: httpx.Response(400)), random.Random(1)
    )
    with httpx.Client(transport=transport) as http, pytest.raises(eia.AuthError):
        run_ingest(session, http, "secret-key", START, END, chaos=True)
