import logging

from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from grid_ingest.db import engine

logger = logging.getLogger(__name__)
app = FastAPI(title="Grid Ingest + Triage")


@app.get("/health", responses={503: {"description": "Database unavailable"}})
def health() -> dict[str, str]:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except SQLAlchemyError as exc:
        logger.exception("Health check could not reach the database")
        raise HTTPException(503, "database unavailable") from exc
    return {"status": "ok", "database": "ok"}
