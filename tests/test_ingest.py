import random
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select

from grid_ingest.chaos import SURVIVABLE, ChaosTransport
from grid_ingest.eia import AuthError
from grid_ingest.ingest import RunInProgress, run_ingest, start_run
from grid_ingest.models import ApiCall, Error, GridHourly, IngestRun

# Long before EIA-930 data exists, so it never collides with real rows.
START = datetime(2000, 1, 1, tzinfo=UTC)
END = START + timedelta(days=1)
ALL_ROWS = 7 * 8 * 24  # regions x series x hours


def reply(request, value="100"):
    """Answer like EIA: every hour of START's day for each series asked for."""
    params = request.url.params
    facet = "type" if "region-data" in request.url.path else "fueltype"
    rows = [
        {"period": f"2000-01-01T{hour:02}", facet: code, "value": value}
        for hour in range(24)
        for code in params.get_list(f"facets[{facet}][]")
    ]
    if params["facets[respondent][]"] == "TYPO":
        rows = []
    page = rows[int(params["offset"]) :]
    return httpx.Response(200, json={"response": {"total": str(len(rows)), "data": page}})


def ingest(session, value="100", transport=None, chaos=False):
    transport = transport or httpx.MockTransport(lambda request: reply(request, value))
    with httpx.Client(transport=transport) as http:
        run = start_run(session, START, END, chaos=chaos)
        run_ingest(session, run, http, "secret-key")
    return run


def count_stored(session):
    in_window = (GridHourly.hour_utc >= START) & (GridHourly.hour_utc < END)
    return session.scalar(select(func.count()).where(in_window))


def errors(session, run):
    return session.scalars(select(Error).where(Error.run_id == run.id)).all()


def test_rerun_adds_no_duplicates(session):
    first = ingest(session)
    second = ingest(session)

    assert (first.status, first.rows_upserted) == ("succeeded", ALL_ROWS)
    assert (second.status, second.rows_upserted) == ("succeeded", 0)
    assert count_stored(session) == ALL_ROWS
    assert errors(session, first) == errors(session, second) == []
    assert session.scalar(select(func.count()).where(ApiCall.run_id == first.id)) == 21


def test_revisions_are_stored_and_reported_every_time(session):
    ingest(session, "100")
    for value in ("250", "100"):
        run = ingest(session, value)

        assert run.rows_upserted == ALL_ROWS
        assert {e.error_type for e in errors(session, run)} == {"revised_value"}
        assert len(errors(session, run)) == ALL_ROWS
    stored = select(GridHourly.value_mwh).where(GridHourly.hour_utc == START)
    assert set(session.scalars(stored)) == {100.0}


def test_lasting_data_problem_is_reported_once(session):
    first = ingest(session, None)
    second = ingest(session, None)

    assert first.rows_upserted == 0
    assert len(errors(session, first)) == ALL_ROWS
    assert errors(session, second) == []
    # Grouped for triage by series: 8 Claude calls, not 1,344.
    assert len({e.signature for e in errors(session, first)}) == 8


def test_only_one_run_at_a_time(session):
    stuck = start_run(session, START, END)
    with pytest.raises(RunInProgress):
        start_run(session, START, END)

    stuck.started_at = datetime.now(UTC) - timedelta(hours=2)
    session.commit()
    start_run(session, START, END)

    assert (stuck.status, stuck.failure_reason) == ("failed", "stopped before finishing")


def test_rejected_key_stops_the_run(session):
    with pytest.raises(AuthError):
        ingest(session, transport=httpx.MockTransport(lambda _: httpx.Response(403)))

    run = session.scalars(select(IngestRun).order_by(IngestRun.id.desc())).first()
    assert run.status == "failed"
    assert run.failure_reason == "CAISO demand: HTTP 403, EIA rejected the API key"
    assert run.finished_at is not None
    assert session.scalar(select(func.count()).where(ApiCall.run_id == run.id)) == 1
    [error] = errors(session, run)
    assert (error.error_type, error.triage_status) == ("auth", "not_needed")


def test_one_bad_region_does_not_stop_the_rest(session):
    def respond(request):
        down = request.url.params["facets[respondent][]"] == "MISO"
        return httpx.Response(503) if down else reply(request)

    run = ingest(session, transport=httpx.MockTransport(respond))

    assert (run.status, run.rows_upserted) == ("partial", ALL_ROWS * 6 // 7)
    saved = errors(session, run)
    assert len(saved) == 3
    # One shared signature, so one Claude call.
    assert {(e.region, e.signature, e.triage_status) for e in saved} == {
        ("MISO", "server_error:503:-", "pending")
    }
    assert saved[0].detail["attempts"] == 4
    assert session.get(ApiCall, saved[0].api_call_id).attempt == 4


@pytest.mark.parametrize("seed", range(10))
def test_chaos_run_catches_every_kind_and_stores_nothing(session, seed):
    ingest(session)
    transport = ChaosTransport(SURVIVABLE, httpx.MockTransport(reply), random.Random(seed))

    run = ingest(session, transport=transport, chaos=True)

    assert sorted(transport.injected) == sorted(SURVIVABLE)
    assert (run.status, run.chaos, run.rows_upserted) == ("partial", True, 0)
    # Retries and paging absorb the timeout, rate limit, 500 and truncated page.
    assert {e.error_type for e in errors(session, run)} == {
        "empty_response",
        "malformed_response",
        "server_error",
        "missing_hour",
        "duplicate_hour",
        "impossible_value",
        "outlier",
        "revised_value",
    }
    values = select(GridHourly.value_mwh).where(GridHourly.hour_utc >= START)
    assert set(session.scalars(values.where(GridHourly.hour_utc < END))) == {100.0}


def test_chaos_expired_key_stops_the_run(session):
    transport = ChaosTransport(["expired_key"], httpx.MockTransport(reply))

    with pytest.raises(AuthError):
        ingest(session, transport=transport, chaos=True)
