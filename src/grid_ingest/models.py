from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Identity, Index, MetaData, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

REVIEW_BELOW = 0.7  # triage less confident than this needs a person to check it


class Base(DeclarativeBase):
    # Every timestamp carries a time zone. Hours are stored in UTC.
    type_annotation_map = {datetime: DateTime(timezone=True), dict[str, Any]: JSONB}
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


class IngestRun(Base):
    __tablename__ = "ingest_runs"
    __table_args__ = (
        CheckConstraint("status IN ('running', 'succeeded', 'partial', 'failed')", name="status"),
    )

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]
    # partial: finished, but at least one region or dataset could not be loaded
    status: Mapped[str] = mapped_column(server_default="running")
    window_start: Mapped[datetime]
    window_end: Mapped[datetime]
    chaos: Mapped[bool] = mapped_column(server_default="false")
    rows_upserted: Mapped[int] = mapped_column(server_default="0")
    failure_reason: Mapped[str | None]
    # Claude usage, for the per-run cost guard.
    triage_calls: Mapped[int] = mapped_column(server_default="0")
    triage_input_tokens: Mapped[int] = mapped_column(server_default="0")
    triage_output_tokens: Mapped[int] = mapped_column(server_default="0")


class GridHourly(Base):
    """One value per region, series and UTC hour. The primary key makes re-runs safe."""

    __tablename__ = "grid_hourly"

    region: Mapped[str] = mapped_column(primary_key=True)
    # "demand", "demand_forecast", or "generation_<fuel>"
    series: Mapped[str] = mapped_column(primary_key=True)
    hour_utc: Mapped[datetime] = mapped_column(primary_key=True)
    value_mwh: Mapped[float]
    run_id: Mapped[int] = mapped_column(ForeignKey("ingest_runs.id"))
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ApiCall(Base):
    """One row per HTTP attempt, retries included."""

    __tablename__ = "api_calls"

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("ingest_runs.id"), index=True)
    requested_at: Mapped[datetime] = mapped_column(server_default=func.now())
    region: Mapped[str]
    dataset: Mapped[str]
    url: Mapped[str]
    # Must never include api_key.
    params: Mapped[dict[str, Any]]
    attempt: Mapped[int] = mapped_column(server_default="1")
    duration_ms: Mapped[int | None]
    # Null when no response arrived; exception says why.
    status_code: Mapped[int | None]
    response_body: Mapped[str | None]
    exception: Mapped[str | None]


class Error(Base):
    """A detected problem, plus Claude's triage of it once that has run."""

    __tablename__ = "errors"
    __table_args__ = (
        CheckConstraint(
            "triage_status IN ('not_needed', 'pending', 'triaged', 'untriaged')",
            name="triage_status",
        ),
        CheckConstraint("severity IN ('low', 'medium', 'high')", name="severity"),
        CheckConstraint(
            "owner IN ('our_code', 'upstream_api', 'source_data', 'transient')", name="owner"
        ),
        CheckConstraint("confidence BETWEEN 0 AND 1", name="confidence"),
        Index(None, "run_id", "signature"),
    )

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("ingest_runs.id"))
    api_call_id: Mapped[int | None] = mapped_column(ForeignKey("api_calls.id"))
    detected_at: Mapped[datetime] = mapped_column(server_default=func.now())
    error_type: Mapped[str]
    # type + status code + field: errors sharing a signature cost one Claude call.
    signature: Mapped[str]
    region: Mapped[str | None]
    series: Mapped[str | None]
    hour_utc: Mapped[datetime | None]
    detail: Mapped[dict[str, Any]]

    triage_status: Mapped[str] = mapped_column(server_default="pending")
    category: Mapped[str | None]
    root_cause: Mapped[str | None]
    owner: Mapped[str | None]
    severity: Mapped[str | None] = mapped_column(index=True)
    suggested_fix: Mapped[str | None]
    confidence: Mapped[float | None]

    run: Mapped[IngestRun] = relationship()

    @property
    def injected(self) -> bool:
        return self.run.chaos

    @property
    def needs_review(self) -> bool:
        return self.confidence is not None and self.confidence < REVIEW_BELOW
