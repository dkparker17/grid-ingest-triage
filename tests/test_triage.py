import json
from datetime import UTC, datetime, timedelta

import anthropic
import httpx2  # what the Anthropic SDK is built on
import pytest

from grid_ingest.models import ApiCall, Error, GridHourly, IngestRun
from grid_ingest.triage import BODY_LIMIT, triage_open_errors

START = datetime(2000, 1, 1, tzinfo=UTC)
GOOD = {
    "category": "data",
    "root_cause": "NYISO published zeros.",
    "owner": "source_data",
    "severity": "high",
    "suggested_fix": "Wait for a corrected forecast.",
    "confidence": 0.9,
}


class FakeClaude:
    """Answers the real SDK over a fake network. Replies are used in order, then repeated."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []
        http = anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(self._respond))
        self.client = anthropic.Anthropic(api_key="test", max_retries=0, http_client=http)

    def _respond(self, request):
        self.requests.append(json.loads(request.content))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def described(self, index=0):
        return json.loads(self.requests[index]["messages"][0]["content"])


def says(answer, stop_reason="end_turn"):
    text = answer if isinstance(answer, str) else json.dumps(answer)
    message = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 100},
    }
    return httpx2.Response(200, json=message)


@pytest.fixture
def add_run(session):
    # Real errors in a local database must not be picked up by these tests.
    session.query(Error).update({"triage_status": "not_needed"})

    def add_run(chaos=False):
        run = IngestRun(window_start=START, window_end=START + timedelta(days=1), chaos=chaos)
        session.add(run)
        session.commit()
        return run

    return add_run


@pytest.fixture
def run(add_run):
    return add_run()


def add_error(session, run, kind="impossible_value", region="NYISO", hour=0, **fields):
    error = Error(
        run_id=run.id,
        error_type=kind,
        signature=f"{kind}:-:demand",
        region=region,
        series="demand",
        hour_utc=START + timedelta(hours=hour),
        detail={"value": 0.0},
        **fields,
    )
    session.add(error)
    session.commit()
    return error


def test_one_call_covers_a_whole_group(session, run):
    errors = [add_error(session, run, hour=h) for h in range(5)]
    errors.append(add_error(session, run, region="PJM", hour=7))
    claude = FakeClaude(says(GOOD))

    triage_open_errors(session, run, claude.client)

    assert len(claude.requests) == 1
    for error in errors:
        assert error.triage_status == "triaged"
        assert {field: getattr(error, field) for field in GOOD} == GOOD
    assert (run.triage_calls, run.triage_input_tokens, run.triage_output_tokens) == (1, 1000, 100)
    sent = claude.described()
    assert sent["errors_in_group"] == 6
    assert sent["regions"]["NYISO"] == {
        "errors": 5,
        "first_hour": "2000-01-01T00:00:00+00:00",
        "last_hour": "2000-01-01T04:00:00+00:00",
    }


def test_data_errors_include_the_other_series(session, run):
    for series, region in [("demand_forecast", "NYISO"), ("demand", "NYISO"), ("demand", "PJM")]:
        session.add(
            GridHourly(region=region, series=series, hour_utc=START, value_mwh=7.0, run_id=run.id)
        )
    add_error(session, run)
    claude = FakeClaude(says(GOOD))

    triage_open_errors(session, run, claude.client)

    assert claude.described()["other_series_same_hour"] == {"demand_forecast": 7.0}


def test_request_errors_include_the_failed_call(session, run):
    call = ApiCall(
        run_id=run.id,
        region="MISO",
        dataset="demand",
        url="https://api.eia.gov/x",
        params={"offset": 0},
        status_code=503,
        response_body="x" * (BODY_LIMIT + 1),
    )
    session.add(call)
    session.commit()
    add_error(session, run, "server_error", api_call_id=call.id)
    claude = FakeClaude(says(GOOD))

    triage_open_errors(session, run, claude.client)

    response = claude.described()["response"]
    assert (response["status_code"], response["body_truncated"]) == (503, True)
    assert len(response["body"]) == BODY_LIMIT


def test_injected_and_real_errors_are_not_grouped(session, add_run):
    real, chaos = add_run(), add_run(chaos=True)
    add_error(session, real)
    add_error(session, chaos)
    claude = FakeClaude(says(GOOD))

    triage_open_errors(session, chaos, claude.client)

    assert len(claude.requests) == 2


@pytest.mark.parametrize(
    "bad_reply",
    [
        says("not json"),
        says({**GOOD, "owner": "nobody"}),
        says({**GOOD, "confidence": 1.5}),
        says(json.dumps(GOOD)[:40], stop_reason="max_tokens"),
        says("", stop_reason="refusal"),
    ],
    ids=["not json", "unknown owner", "impossible confidence", "cut off", "refusal"],
)
def test_bad_reply_leaves_one_group_untriaged_and_keeps_going(session, run, bad_reply):
    first = add_error(session, run, "impossible_value")
    second = add_error(session, run, "missing_hour")
    claude = FakeClaude(bad_reply, says(GOOD))

    triage_open_errors(session, run, claude.client)

    assert (first.triage_status, first.severity) == ("untriaged", None)
    assert second.triage_status == "triaged"
    assert run.triage_input_tokens == 2000  # the bad reply still cost tokens


@pytest.mark.parametrize(
    "failure",
    [httpx2.ConnectError("down"), httpx2.Response(401), httpx2.Response(529)],
    ids=["unreachable", "bad key", "overloaded"],
)
def test_claude_outage_stops_asking_and_next_run_retries(session, run, failure):
    errors = [add_error(session, run, kind) for kind in ("impossible_value", "missing_hour")]
    claude = FakeClaude(failure)

    triage_open_errors(session, run, claude.client)

    assert len(claude.requests) == 1
    assert {e.triage_status for e in errors} == {"untriaged"}

    triage_open_errors(session, run, FakeClaude(says(GOOD)).client)

    assert {e.triage_status for e in errors} == {"triaged"}


def test_call_cap(session, run):
    errors = [add_error(session, run, kind) for kind in ("a", "b", "c")]
    claude = FakeClaude(says(GOOD))

    triage_open_errors(session, run, claude.client, max_calls=2)

    assert len(claude.requests) == 2
    assert [e.triage_status for e in errors] == ["triaged", "triaged", "untriaged"]


def test_no_key_marks_errors_untriaged(session, run):
    error = add_error(session, run)

    triage_open_errors(session, run, None)

    assert error.triage_status == "untriaged"


@pytest.mark.parametrize(("confidence", "review"), [(None, False), (0.69, True), (0.7, False)])
def test_low_confidence_needs_review(confidence, review):
    assert Error(confidence=confidence).needs_review is review
