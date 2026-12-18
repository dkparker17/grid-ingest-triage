"""Allow runs that finish with some requests failed"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_ingest_runs_status"), "ingest_runs")
    op.create_check_constraint(
        op.f("ck_ingest_runs_status"),
        "ingest_runs",
        "status IN ('running', 'succeeded', 'partial', 'failed')",
    )


def downgrade() -> None:
    op.execute("UPDATE ingest_runs SET status = 'failed' WHERE status = 'partial'")
    op.drop_constraint(op.f("ck_ingest_runs_status"), "ingest_runs")
    op.create_check_constraint(
        op.f("ck_ingest_runs_status"), "ingest_runs", "status IN ('running', 'succeeded', 'failed')"
    )
