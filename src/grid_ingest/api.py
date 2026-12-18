import logging
from collections import defaultdict
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from datetime import date as Date
from typing import Annotated, Any, Literal

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from grid_ingest.config import settings
from grid_ingest.db import engine
from grid_ingest.eia import REGIONS, EiaError
from grid_ingest.ingest import RunInProgress, start_run
from grid_ingest.models import Error, GridHourly, IngestRun
from grid_ingest.pipeline import choose_window, execute

MAX_GRID_RANGE = timedelta(days=31)

logger = logging.getLogger(__name__)
app = FastAPI(
    title="Grid Ingest + Triage",
    description="Hourly U.S. power-grid data from EIA, with AI-assisted error triage.",
)


def get_session() -> Iterator[Session]:
    with Session(engine) as session:
        yield session


SessionDep = Annotated[Session, Depends(get_session)]
Limit = Annotated[int, Query(ge=1, le=1000)]
Region = Literal[tuple(REGIONS)]


class IngestRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"example": {"date": "2026-12-17"}})

    date: Date | None = None


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    status: str
    started_at: datetime
    finished_at: datetime | None
    window_start: datetime
    window_end: datetime
    chaos: bool
    rows_upserted: int
    failure_reason: str | None
    triage_calls: int
    triage_input_tokens: int
    triage_output_tokens: int


class ErrorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    run_id: int
    injected: bool
    detected_at: datetime
    error_type: str
    signature: str
    region: str | None
    series: str | None
    hour_utc: datetime | None
    detail: dict[str, Any]
    triage_status: str
    category: str | None
    root_cause: str | None
    owner: str | None
    severity: str | None
    suggested_fix: str | None
    confidence: float | None
    needs_review: bool


class GridHour(BaseModel):
    hour_utc: datetime
    values_mwh: dict[str, float]


class GridOut(BaseModel):
    region: str
    start: datetime
    end: datetime
    hours: list[GridHour]


@app.get("/health", responses={503: {"description": "Database unavailable"}})
def health() -> dict[str, str]:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        logger.exception("Health check could not reach the database")
        raise HTTPException(503, "database unavailable") from exc
    return {"status": "ok", "database": "ok"}


# The JSON body is required even when empty ({}). Browsers then refuse to let other websites
# trigger a run, which would spend Claude credit.
@app.post(
    "/ingest",
    status_code=202,
    responses={
        409: {"description": "A run is already in progress"},
        503: {"description": "EIA_API_KEY is not set"},
    },
)
def ingest(request: IngestRequest, background: BackgroundTasks, session: SessionDep) -> RunOut:
    """Start a run in the background. Check on it with GET /runs.

    Loads the given UTC day and the 48 hours before it. Without a date, loads everything since
    the last successful run.
    """
    if not settings.eia_api_key.get_secret_value():
        raise HTTPException(503, "EIA_API_KEY is not set")
    try:
        start, end = choose_window(session, request.date, datetime.now(UTC))
        run = start_run(session, start, end)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except RunInProgress as exc:
        raise HTTPException(409, str(exc)) from exc
    background.add_task(execute_in_background, run.id)
    return RunOut.model_validate(run)


def execute_in_background(run_id: int) -> None:
    with Session(engine) as session:
        try:
            execute(session, session.get_one(IngestRun, run_id))
        except EiaError as exc:
            logger.error("Run %d failed: %s", run_id, exc)  # already saved on the run


@app.get("/runs")
def runs(session: SessionDep, limit: Limit = 20) -> list[RunOut]:
    """Recent runs, newest first."""
    return session.scalars(select(IngestRun).order_by(IngestRun.id.desc()).limit(limit)).all()


@app.get("/errors")
def errors(
    session: SessionDep,
    severity: Literal["low", "medium", "high"] | None = None,
    region: Region | None = None,
    run_id: int | None = None,
    include_injected: bool = False,
    limit: Limit = 100,
) -> list[ErrorOut]:
    """Detected problems with Claude's triage, newest first.

    Errors injected by chaos runs are left out unless include_injected is true.
    """
    query = select(Error).join(Error.run).options(joinedload(Error.run))
    if severity:
        query = query.where(Error.severity == severity)
    if region:
        query = query.where(Error.region == region)
    if run_id is not None:
        query = query.where(Error.run_id == run_id)
    if not include_injected:
        query = query.where(IngestRun.chaos.is_(False))
    return session.scalars(query.order_by(Error.id.desc()).limit(limit)).all()


@app.get("/grid/{region}")
def grid(
    region: Region,
    session: SessionDep,
    start: datetime | None = None,
    end: datetime | None = None,
) -> GridOut:
    """Stored hours from start up to, not including, end. Times without an offset are UTC.

    Defaults to the last 7 days.
    """
    end = _as_utc(end) if end else datetime.now(UTC)
    start = _as_utc(start) if start else end - timedelta(days=7)
    if start >= end:
        raise HTTPException(422, "start must be before end")
    if end - start > MAX_GRID_RANGE:
        raise HTTPException(422, f"ask for at most {MAX_GRID_RANGE.days} days at a time")
    rows = session.execute(
        select(GridHourly.hour_utc, GridHourly.series, GridHourly.value_mwh)
        .where(GridHourly.region == region, GridHourly.hour_utc >= start, GridHourly.hour_utc < end)
        .order_by(GridHourly.hour_utc, GridHourly.series)
    )
    hours: dict[datetime, dict[str, float]] = defaultdict(dict)
    for hour, series, value in rows:
        hours[hour][series] = value
    return GridOut(
        region=region,
        start=start,
        end=end,
        hours=[GridHour(hour_utc=hour, values_mwh=values) for hour, values in hours.items()],
    )


def _as_utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
