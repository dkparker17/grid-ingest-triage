from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import func, select

from grid_ingest import eia
from grid_ingest.ingest import run_ingest
from grid_ingest.models import ApiCall, GridHourly, IngestRun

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


@respx.mock
def test_failed_run_records_why(session):
    respx.get(url__startswith=eia.BASE_URL).respond(403)

    with pytest.raises(eia.EiaError):
        ingest(session)

    run = session.scalars(select(IngestRun).order_by(IngestRun.id.desc())).first()
    assert (run.status, run.failure_reason) == ("failed", "CAISO demand: HTTP 403")
    assert run.finished_at is not None
    assert session.scalar(select(ApiCall.status_code).where(ApiCall.run_id == run.id)) == 403
