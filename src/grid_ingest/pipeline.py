"""One full run: choose the hours, load them, then triage what went wrong."""

from datetime import UTC, date, datetime, time, timedelta

import anthropic
import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from grid_ingest.config import settings
from grid_ingest.ingest import run_ingest
from grid_ingest.models import IngestRun
from grid_ingest.triage import triage_open_errors

DAY = timedelta(days=1)
LOOKBACK = timedelta(hours=48)  # reload recent hours to catch EIA's revisions
MAX_CATCH_UP = timedelta(days=14)


def choose_window(session: Session, day: date | None, now: datetime) -> tuple[datetime, datetime]:
    """Return the UTC hours to load, as a start and an end that is not included.

    With a day, that is the day and the lookback before it. Without one, it is everything since
    the last successful run plus the lookback, up to the most recent midnight. Today is left out
    because EIA is still publishing it.
    """
    if day:
        start = datetime.combine(day, time(), UTC)
        this_hour = now.replace(minute=0, second=0, microsecond=0)
        if start >= this_hour:
            raise ValueError(f"{day} has no data yet")
        return start - LOOKBACK, min(start + DAY, this_hour)

    end = datetime.combine(now.date(), time(), UTC)
    loaded_to = session.scalar(
        select(func.max(IngestRun.window_end)).where(
            IngestRun.status == "succeeded", IngestRun.chaos.is_(False)
        )
    )
    start = min(loaded_to or end, end - DAY) - LOOKBACK
    return max(start, end - MAX_CATCH_UP), end


def execute(session: Session, run: IngestRun, transport: httpx.BaseTransport | None = None) -> None:
    """Load the run's hours and triage its errors. Raises AuthError if EIA rejects the key."""
    eia_key = settings.eia_api_key.get_secret_value()
    with httpx.Client(timeout=10, transport=transport) as http:
        run_ingest(session, run, http, eia_key)
    claude_key = settings.anthropic_api_key.get_secret_value()
    claude = anthropic.Anthropic(api_key=claude_key, timeout=60) if claude_key else None
    triage_open_errors(session, run, claude)
