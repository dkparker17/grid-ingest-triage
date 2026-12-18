"""Create ingest_runs, grid_hourly, api_calls and errors"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ingest_runs",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(), server_default="running", nullable=False),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("window_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("chaos", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("rows_upserted", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failure_reason", sa.String(), nullable=True),
        sa.Column("triage_calls", sa.Integer(), server_default="0", nullable=False),
        sa.Column("triage_input_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("triage_output_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed')", name=op.f("ck_ingest_runs_status")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ingest_runs")),
    )
    op.create_table(
        "api_calls",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column(
            "requested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("region", sa.String(), nullable=False),
        sa.Column("dataset", sa.String(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("params", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("attempt", sa.Integer(), server_default="1", nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("response_body", sa.String(), nullable=True),
        sa.Column("exception", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["run_id"], ["ingest_runs.id"], name=op.f("fk_api_calls_run_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_calls")),
    )
    op.create_index(op.f("ix_api_calls_run_id"), "api_calls", ["run_id"], unique=False)
    op.create_table(
        "grid_hourly",
        sa.Column("region", sa.String(), nullable=False),
        sa.Column("series", sa.String(), nullable=False),
        sa.Column("hour_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("value_mwh", sa.Double(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["run_id"], ["ingest_runs.id"], name=op.f("fk_grid_hourly_run_id")),
        sa.PrimaryKeyConstraint("region", "series", "hour_utc", name=op.f("pk_grid_hourly")),
    )
    op.create_table(
        "errors",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("api_call_id", sa.Integer(), nullable=True),
        sa.Column(
            "detected_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("error_type", sa.String(), nullable=False),
        sa.Column("signature", sa.String(), nullable=False),
        sa.Column("region", sa.String(), nullable=True),
        sa.Column("series", sa.String(), nullable=True),
        sa.Column("hour_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("detail", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("triage_status", sa.String(), server_default="pending", nullable=False),
        sa.Column("category", sa.String(), nullable=True),
        sa.Column("root_cause", sa.String(), nullable=True),
        sa.Column("owner", sa.String(), nullable=True),
        sa.Column("severity", sa.String(), nullable=True),
        sa.Column("suggested_fix", sa.String(), nullable=True),
        sa.Column("confidence", sa.Double(), nullable=True),
        sa.CheckConstraint(
            "owner IN ('our_code', 'upstream_api', 'source_data', 'transient')",
            name=op.f("ck_errors_owner"),
        ),
        sa.CheckConstraint(
            "severity IN ('low', 'medium', 'high')", name=op.f("ck_errors_severity")
        ),
        sa.CheckConstraint(
            "triage_status IN ('not_needed', 'pending', 'triaged', 'untriaged')",
            name=op.f("ck_errors_triage_status"),
        ),
        sa.CheckConstraint("confidence BETWEEN 0 AND 1", name=op.f("ck_errors_confidence")),
        sa.ForeignKeyConstraint(
            ["api_call_id"], ["api_calls.id"], name=op.f("fk_errors_api_call_id")
        ),
        sa.ForeignKeyConstraint(["run_id"], ["ingest_runs.id"], name=op.f("fk_errors_run_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_errors")),
    )
    op.create_index(
        op.f("ix_errors_run_id_signature"), "errors", ["run_id", "signature"], unique=False
    )
    op.create_index(op.f("ix_errors_severity"), "errors", ["severity"], unique=False)


def downgrade() -> None:
    op.drop_table("errors")
    op.drop_table("grid_hourly")
    op.drop_table("api_calls")
    op.drop_table("ingest_runs")
