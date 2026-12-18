import re
from datetime import UTC, datetime, timedelta

import pytest

from grid_ingest import report
from grid_ingest.models import ApiCall, Error, GridHourly, IngestRun

# Far in the future, so this is the latest run even in a local database with real ones.
NOW = datetime(2100, 1, 4, 12, 30, tzinfo=UTC)
END = datetime(2100, 1, 4, tzinfo=UTC)
START = END - timedelta(hours=report.CHART_HOURS)


@pytest.fixture
def add_run(session):
    def add_run(status="succeeded", **fields):
        defaults = {"window_start": START, "window_end": END, "finished_at": NOW}
        run = IngestRun(**{**defaults, "status": status, **fields})
        session.add(run)
        session.commit()
        return run

    return add_run


def add_error(session, run, **fields):
    defaults = {
        "error_type": "impossible_value",
        "signature": "impossible_value:-:demand_forecast",
        "region": "NYISO",
        "series": "demand_forecast",
        "hour_utc": START,
        "detected_at": NOW - timedelta(hours=1),
        "detail": {},
        "severity": "high",
        "owner": "source_data",
        "confidence": 0.6,
        "root_cause": "Zeros were published.",
        "suggested_fix": "Run `python -m grid_ingest run` again.",
    }
    session.add(Error(run_id=run.id, **{**defaults, **fields}))
    session.commit()


def test_good_run(session, add_run):
    run = add_run(rows_upserted=3960)
    session.add(
        GridHourly(region="PJM", series="demand", hour_utc=START, value_mwh=118400, run_id=run.id)
    )
    for attempt in (1, 2):
        session.add(
            ApiCall(
                run_id=run.id, region="PJM", dataset="demand", url="", params={}, attempt=attempt
            )
        )
    session.commit()

    page = report.build_page(session, NOW)

    assert "The last run loaded all seven regions" in page
    assert "It covers Jan 1 to Jan 3." in page
    assert "3,960" in page
    assert "2<small>1 was a retry" in page
    assert "Peak 118.4 GW" in page
    assert page.count("No data for these days") == 6
    assert "Nothing serious to report" in page


def test_problem_is_explained(session, add_run):
    run = add_run("partial")
    for hour in range(17):
        add_error(session, run, hour_utc=START + timedelta(hours=hour))

    page = report.build_page(session, NOW)

    assert "The last run could not load everything" in page
    assert page.count('<details class="problem"') == 1
    assert '<details class="problem" open>' in page
    assert "Impossible values: demand forecast" in page
    assert "17 hours, Jan 1" in page
    assert "17 hours flagged" in page
    assert "Run <code>python -m grid_ingest run</code> again." in page
    assert "60% confident, so a person should check this" in page


def test_failed_run_never_shows_the_raw_error(session, add_run):
    add_run("failed", failure_reason="could not connect to db.internal as admin")

    page = report.build_page(session, NOW)

    assert "The last run stopped early" in page
    assert "db.internal" not in page


def test_text_from_claude_is_escaped(session, add_run):
    attack = "<script>alert(1)</script>"
    add_error(session, add_run(), root_cause=attack, suggested_fix=f"`{attack}`")

    page = report.build_page(session, NOW)

    assert attack not in page
    assert page.count("&lt;script&gt;alert(1)") == 2


def test_chaos_runs_are_left_out(session, add_run):
    add_run(rows_upserted=1234)
    add_error(session, add_run(chaos=True, rows_upserted=5678))

    page = report.build_page(session, NOW)

    assert "1,234" in page
    assert "5,678" not in page
    assert "Zeros were published" not in page


def test_urgent_problems_come_first_and_low_ones_are_summed_up(session, add_run):
    run = add_run()
    for severity, cause in [("low", "minor"), ("medium", "middling"), ("high", "major")]:
        add_error(session, run, signature=severity, severity=severity, root_cause=cause)
    add_error(session, run, signature="new", severity=None, root_cause=None, confidence=None)

    page = report.build_page(session, NOW)

    order = [page.index(text) for text in ("major", "middling", "hasn't explained")]
    assert order == sorted(order)
    assert "minor" not in page
    assert "Also found, less urgent: impossible values." in page


def test_page_before_any_run():
    page = report.render({"now": NOW, "run": None})

    assert "No runs yet" in page


def test_missing_hours_leave_a_gap_in_the_line():
    demand = [100.0] * 72
    demand[10] = None

    chart = report.draw_chart(demand, [110.0] * 72, [False] * 72)

    assert chart["demand"].count("M") == 2
    assert chart["forecast"].count("M") == 1


@pytest.mark.parametrize(
    ("low", "high"), [(11.0, 16.3), (81.2, 118.4), (0.0, 0.0), (50.0, 50.0), (0.031, 0.034)]
)
def test_axis_covers_the_data_with_round_numbers(low, high):
    ticks = report.axis_ticks(low, high)

    assert ticks[0] <= low <= high <= ticks[-1]
    assert 2 <= len(ticks) <= 6
    assert all(re.fullmatch(r"-?\d+(\.\d+)?", f"{tick:g}") for tick in ticks)
