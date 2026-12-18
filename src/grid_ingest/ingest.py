"""Load EIA readings into grid_hourly, recording each run and API call."""

import logging
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from grid_ingest.checks import Finding, Key, check_region
from grid_ingest.eia import DATASETS, REGIONS, AuthError, EiaClient, EiaError, Reading
from grid_ingest.models import ApiCall, Error, GridHourly, IngestRun

# A run that has been going this long was killed before it could finish.
ABANDONED_AFTER = timedelta(hours=1)

logger = logging.getLogger(__name__)


class RunInProgress(Exception):
    pass


def start_run(session: Session, start: datetime, end: datetime, chaos: bool = False) -> IngestRun:
    """Create a run for the UTC hours from start up to, not including, end. One at a time."""
    session.execute(select(func.pg_advisory_xact_lock(1)))  # so two callers can't both start
    for other in session.scalars(select(IngestRun).where(IngestRun.status == "running")):
        if datetime.now(UTC) - other.started_at < ABANDONED_AFTER:
            session.rollback()
            raise RunInProgress("a run is already in progress")
        other.status = "failed"
        other.failure_reason = "stopped before finishing"
    run = IngestRun(window_start=start, window_end=end, rows_upserted=0, chaos=chaos)
    session.add(run)
    session.commit()
    return run


def run_ingest(session: Session, run: IngestRun, http: httpx.Client, api_key: str) -> None:
    """Load every region and dataset for the run's hours.

    Failed requests and bad data are saved to errors and the run carries on. Only a rejected
    API key stops it. A chaos run does everything except write to grid_hourly.
    """
    run_id, start, end, chaos = run.id, run.window_start, run.window_end, run.chaos

    def record(call: ApiCall) -> None:
        # Committed straight away so the log survives if the run fails.
        call.run_id = run_id
        session.add(call)
        session.commit()

    client = EiaClient(http, api_key, record)
    status = "succeeded"
    try:
        for region in REGIONS:
            fetched: dict[str, list[Reading]] = {}
            for dataset in DATASETS:
                try:
                    pages = client.fetch(region, dataset, start, end)
                    fetched[dataset] = [reading for page in pages for reading in page]
                except EiaError as exc:
                    save_request_error(session, run_id, region, dataset, exc)
                    if isinstance(exc, AuthError):
                        raise
                    status = "partial"
                    logger.error("%s", exc)

            stored = stored_values(session, region, start, end)
            clean, findings = check_region(region, fetched, stored, start, end)
            if not chaos:  # injected values must never reach grid_hourly
                run.rows_upserted += upsert(session, run_id, region, clean)
                findings = drop_already_reported(session, region, start, end, findings)
            save_findings(session, run_id, region, findings)
            session.commit()
            logger.info("%s: %d readings, %d problems", region, len(clean), len(findings))
    except Exception as exc:
        session.rollback()
        run.status = "failed"
        run.failure_reason = str(exc)
        run.finished_at = datetime.now(UTC)
        session.commit()
        raise
    run.status = status
    run.finished_at = datetime.now(UTC)
    session.commit()


def save_request_error(
    session: Session, run_id: int, region: str, dataset: str, error: EiaError
) -> None:
    status_code = error.call.status_code
    session.add(
        Error(
            run_id=run_id,
            api_call_id=error.call.id,
            error_type=error.error_type,
            signature=signature(error.error_type, status_code),
            region=region,
            detail={
                "message": str(error),
                "dataset": dataset,
                "status_code": status_code,
                "attempts": error.call.attempt,
            },
            # A rejected key has one known fix, so there is nothing to triage.
            triage_status="not_needed" if isinstance(error, AuthError) else "pending",
        )
    )
    session.commit()


def stored_values(
    session: Session, region: str, start: datetime, end: datetime
) -> dict[Key, float]:
    rows = session.execute(
        select(GridHourly.series, GridHourly.hour_utc, GridHourly.value_mwh).where(
            GridHourly.region == region, GridHourly.hour_utc >= start, GridHourly.hour_utc < end
        )
    )
    return {(series, hour): value for series, hour, value in rows}


def drop_already_reported(
    session: Session, region: str, start: datetime, end: datetime, findings: list[Finding]
) -> list[Finding]:
    """The lookback sees each hour several times. Report a problem only the first time.

    Revisions are always kept, since each one is a new change.
    """
    rows = session.execute(
        select(Error.error_type, Error.series, Error.hour_utc)
        .join(IngestRun, Error.run_id == IngestRun.id)
        .where(
            IngestRun.chaos.is_(False),
            Error.region == region,
            Error.hour_utc >= start,
            Error.hour_utc < end,
        )
    )
    reported = {tuple(row) for row in rows}
    return [
        finding
        for finding in findings
        if finding.error_type == "revised_value"
        or (finding.error_type, finding.series, finding.hour_utc) not in reported
    ]


def signature(error_type: str, status_code: int | None = None, field: str | None = None) -> str:
    """Errors that share a signature are triaged together, with one Claude call."""
    return f"{error_type}:{status_code or '-'}:{field or '-'}"


def save_findings(session: Session, run_id: int, region: str, findings: list[Finding]) -> None:
    session.add_all(
        Error(
            run_id=run_id,
            error_type=finding.error_type,
            signature=signature(finding.error_type, field=finding.series),
            region=region,
            series=finding.series,
            hour_utc=finding.hour_utc,
            detail=finding.detail,
        )
        for finding in findings
    )


def upsert(session: Session, run_id: int, region: str, readings: list[Reading]) -> int:
    """Insert new hours and update changed ones. Returns how many rows were written."""
    rows = [{"region": region, "run_id": run_id, **reading._asdict()} for reading in readings]
    if not rows:
        return 0
    stmt = insert(GridHourly).values(rows)
    stmt = stmt.on_conflict_do_update(
        constraint=GridHourly.__table__.primary_key,
        set_={
            "value_mwh": stmt.excluded.value_mwh,
            "run_id": stmt.excluded.run_id,
            "updated_at": func.now(),
        },
        where=GridHourly.value_mwh != stmt.excluded.value_mwh,
    )
    # rowcount is unreliable here; RETURNING lists exactly the rows written.
    return len(session.execute(stmt.returning(GridHourly.region)).all())
