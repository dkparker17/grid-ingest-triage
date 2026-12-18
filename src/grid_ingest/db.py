from sqlalchemy import create_engine

from grid_ingest.config import settings

# pre_ping replaces dead connections; the short timeout lets /health fail fast.
engine = create_engine(
    settings.database_url, pool_pre_ping=True, connect_args={"connect_timeout": 3}
)
