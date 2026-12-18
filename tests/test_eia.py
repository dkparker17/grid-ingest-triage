from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from grid_ingest import eia
from grid_ingest.eia import EiaClient, EiaError, Reading

KEY = "secret-key"
START = datetime(2000, 1, 1, tzinfo=UTC)
END = START + timedelta(days=1)
DEMAND_URL = f"{eia.BASE_URL}/region-data/data/"


def row(hour, value="100", **code):
    return {"period": f"2000-01-01T{hour:02}", "value": value, **(code or {"type": "D"})}


def body(rows, total=None):
    # EIA sends the total as a string.
    return {"response": {"total": str(len(rows) if total is None else total), "data": rows}}


@pytest.fixture
def calls():
    return []


@pytest.fixture
def client(calls):
    with httpx.Client() as http:
        yield EiaClient(http, KEY, calls.append)


def fetch(client, dataset="demand"):
    return [r for page in client.fetch("ERCOT", dataset, START, END) for r in page]


@respx.mock
def test_converts_strings_to_numbers_and_hours_to_utc(client):
    route = respx.get(DEMAND_URL).respond(json=body([row(5, "58874"), row(6, None)]))

    assert fetch(client) == [
        Reading("demand", START + timedelta(hours=5), 58874.0),
        Reading("demand", START + timedelta(hours=6), None),
    ]
    sent = route.calls.last.request.url.params
    assert sent["facets[respondent][]"] == "ERCO"
    assert (sent["start"], sent["end"]) == ("2000-01-01T00", "2000-01-01T23")


@respx.mock
def test_maps_fuel_codes_to_series(client):
    respx.get(f"{eia.BASE_URL}/fuel-type-data/data/").respond(
        json=body([{**row(0, fueltype="SUN"), "type-name": "Solar"}])
    )

    assert fetch(client, "generation")[0].series == "generation_solar"


@respx.mock
def test_pages_until_every_row_arrives(client, calls):
    route = respx.get(DEMAND_URL).mock(
        side_effect=[
            httpx.Response(200, json=body([row(0), row(1)], total=3)),
            httpx.Response(200, json=body([row(2)], total=3)),
        ]
    )

    assert [r.hour_utc.hour for r in fetch(client)] == [0, 1, 2]
    assert [c.request.url.params["offset"] for c in route.calls] == ["0", "2"]
    assert len(calls) == 2


@respx.mock
def test_raises_when_rows_run_out_early(client):
    respx.get(DEMAND_URL).mock(
        side_effect=[
            httpx.Response(200, json=body([row(0)], total=3)),
            httpx.Response(200, json=body([], total=3)),
        ]
    )

    with pytest.raises(EiaError, match="1 of 3"):
        fetch(client)


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ReadTimeout("slow"),
        httpx.ConnectError("reset"),
        httpx.Response(500),
        httpx.Response(503),
    ],
)
@respx.mock
def test_retries_with_backoff_until_it_works(client, calls, waits, failure):
    ok = httpx.Response(200, json=body([row(0)]))
    respx.get(DEMAND_URL).mock(side_effect=[failure, failure, ok])

    assert len(fetch(client)) == 1
    assert waits == [1, 2]
    assert [c.attempt for c in calls] == [1, 2, 3]


@pytest.mark.parametrize(("header", "waited"), [("7", 7), ("9999", 60), ("soon", 1), (None, 1)])
@respx.mock
def test_rate_limit_waits_as_long_as_eia_asks(client, waits, header, waited):
    limited = httpx.Response(429, headers={"Retry-After": header} if header else {})
    respx.get(DEMAND_URL).mock(side_effect=[limited, httpx.Response(200, json=body([row(0)]))])

    fetch(client)

    assert waits == [waited]


@pytest.mark.parametrize(
    ("reply", "error_type", "attempts"),
    [
        ({"side_effect": httpx.ReadTimeout(f"?api_key={KEY}")}, "connection", 4),
        ({"return_value": httpx.Response(429)}, "rate_limit", 4),
        ({"return_value": httpx.Response(503)}, "server_error", 4),
        ({"return_value": httpx.Response(403, text=f"bad key {KEY}")}, "auth", 1),
        ({"return_value": httpx.Response(400)}, "bad_request", 1),
        ({"return_value": httpx.Response(200, json=body([]))}, "empty_response", 1),
        ({"return_value": httpx.Response(200, text="<html>")}, "malformed_response", 1),
        ({"return_value": httpx.Response(200, json={"oops": 1})}, "malformed_response", 1),
        (
            {"return_value": httpx.Response(200, json=body([row(0, "n/a")]))},
            "malformed_response",
            1,
        ),
    ],
)
@respx.mock
def test_lasting_failures(client, calls, reply, error_type, attempts):
    respx.get(DEMAND_URL).mock(**reply)

    with pytest.raises(EiaError) as caught:
        fetch(client)

    assert caught.value.error_type == error_type
    assert caught.value.call is calls[-1]
    assert len(calls) == attempts
    for call in calls:
        assert KEY not in f"{call.url} {call.params} {call.response_body} {call.exception}"
    assert KEY not in f"{caught.value} {caught.value.__context__}"
