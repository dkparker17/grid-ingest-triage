"""Load EIA readings into grid_hourly, recording each run and API call."""

import logging
from datetime import UTC, datetime

import httpx
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from grid_ingest.eia import DATASETS, REGIONS, EiaClient, Reading
from grid_ingest.models import ApiCall, GridHourly, IngestRun

logger = logging.getLogger(__name__)


def run_ingest(
    session: Session, http: httpx.Client, api_key: str, start: datetime, end: datetime
) -> IngestRun:
    """Load every region and dataset for the UTC hours from start up to, not including, end."""
    run = IngestRun(window_start=start, window_end=end, rows_upserted=0)
    session.add(run)
    session.commit()
    run_id = run.id

    def record(call: ApiCall) -> None:
        # Committed straight away so the log survives if the run fails.
        call.run_id = run_id
        session.add(call)
        session.commit()

    client = EiaClient(http, api_key, record)
    try:
        for region in REGIONS:
            for dataset in DATASETS:
                received = 0
                for readings in client.fetch(region, dataset, start, end):
                    received += len(readings)
                    run.rows_upserted += upsert(session, run_id, region, readings)
                    session.commit()
                log = logger.info if received else logger.warning
                log("%s %s: %d readings", region, dataset, received)
    except Exception as exc:
        session.rollback()
        run.status = "failed"
        run.failure_reason = str(exc)
        run.finished_at = datetime.now(UTC)
        session.commit()
        raise
    run.status = "succeeded"
    run.finished_at = datetime.now(UTC)
    session.commit()
    return run


def upsert(session: Session, run_id: int, region: str, readings: list[Reading]) -> int:
    """Insert new hours and update changed ones. Returns how many rows were written."""
    rows = [
        {"region": region, "run_id": run_id, **reading._asdict()}
        for reading in readings
        if reading.value_mwh is not None
    ]
    if len(rows) < len(readings):
        logger.warning("%s: skipped %d empty values", region, len(readings) - len(rows))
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
