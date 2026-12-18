from datetime import UTC, date, datetime, timedelta

import pytest

from grid_ingest.config import Settings
from grid_ingest.models import IngestRun
from grid_ingest.pipeline import choose_window

# Far in the future, so runs in a local database don't affect the results.
NOW = datetime(2100, 1, 20, 12, 23, tzinfo=UTC)
MIDNIGHT = datetime(2100, 1, 20, tzinfo=UTC)


def days(n):
    return timedelta(days=n)


def add_run(session, end, status="succeeded", chaos=False):
    session.add(IngestRun(window_start=end - days(1), window_end=end, status=status, chaos=chaos))
    session.commit()


def test_a_day_includes_the_lookback(session):
    window = choose_window(session, date(2100, 1, 10), NOW)

    assert window == (datetime(2100, 1, 8, tzinfo=UTC), datetime(2100, 1, 11, tzinfo=UTC))


def test_today_stops_at_the_current_hour(session):
    assert choose_window(session, NOW.date(), NOW)[1] == NOW.replace(minute=0)


def test_future_day_is_refused(session):
    with pytest.raises(ValueError, match="no data yet"):
        choose_window(session, date(2100, 1, 21), NOW)


@pytest.mark.parametrize(
    ("last_end", "start"),
    [
        (MIDNIGHT - days(1), MIDNIGHT - days(3)),  # ran last night
        (MIDNIGHT, MIDNIGHT - days(3)),  # already ran today
        (MIDNIGHT - days(5), MIDNIGHT - days(7)),  # missed four nights
        (MIDNIGHT - days(90), MIDNIGHT - days(14)),  # capped
    ],
)
def test_catches_up_since_the_last_success(session, last_end, start):
    add_run(session, last_end)

    assert choose_window(session, None, NOW) == (start, MIDNIGHT)


def test_only_real_successes_count(session):
    add_run(session, MIDNIGHT - days(5))
    add_run(session, MIDNIGHT - days(1), status="partial")
    add_run(session, MIDNIGHT - days(1), status="failed")
    add_run(session, MIDNIGHT - days(1), chaos=True)

    assert choose_window(session, None, NOW)[0] == MIDNIGHT - days(7)


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+psycopg"])
def test_database_url_always_uses_psycopg(scheme):
    url = Settings(database_url=f"{scheme}://u:p@host/db?sslmode=require").database_url

    assert url == "postgresql+psycopg://u:p@host/db?sslmode=require"
