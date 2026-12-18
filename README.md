# Grid Ingest + Triage

[![CI](https://github.com/dkparker17/grid-ingest-triage/actions/workflows/ci.yml/badge.svg)](https://github.com/dkparker17/grid-ingest-triage/actions/workflows/ci.yml)

A Python service that will pull hourly data for seven U.S. power-grid operators from the EIA Open Data API into PostgreSQL and use Claude to triage the errors it finds.

**Status:** foundation in place (database, migrations, health check, CI). Ingest is next.

## Run it

Needs Docker.

```
cp .env.example .env
docker compose up --build
```

Then open http://localhost:8000/health or http://localhost:8000/docs.

## Develop

```
python -m venv .venv
.venv\Scripts\activate        # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest
```

Tests that need Postgres are skipped unless `RUN_DB_TESTS=1` is set. CI always runs them.
