from sqlalchemy import create_engine

from grid_ingest.config import settings

# pre_ping replaces dead connections. Neon's database sleeps when idle, so allow time to wake it.
# Prepared statements are off because they can break behind a connection pooler.
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    connect_args={"connect_timeout": 10, "prepare_threshold": None},
)
