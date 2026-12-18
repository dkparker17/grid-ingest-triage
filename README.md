# Grid Ingest + Triage

[![CI](https://github.com/dkparker17/grid-ingest-triage/actions/workflows/ci.yml/badge.svg)](https://github.com/dkparker17/grid-ingest-triage/actions/workflows/ci.yml)

A Python service that pulls hourly data for seven U.S. power-grid operators from the EIA Open Data API into PostgreSQL. Next it will use Claude to triage the errors it finds.

**Status:** loads demand, forecast and generation by fuel for any UTC day. Retries failed requests and records the ones that can't be recovered. Data checks are next.

## Run it

Needs Docker.

```
cp .env.example .env
docker compose up --build
```

Then open http://localhost:8000/health or http://localhost:8000/docs.

To load a day of data, add a free [EIA API key](https://www.eia.gov/opendata/) to `.env`, then:

```
docker compose up -d
docker compose exec api python -m grid_ingest run --date 2026-12-17
```

Add `--chaos` to inject failures (timeouts, rate limits, outages, malformed replies and more) and watch the run recover. `--chaos expired_key` shows a rejected key stopping the run.

## Develop

```
python -m venv .venv
.venv\Scripts\activate        # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest
```

Tests that need Postgres are skipped unless `RUN_DB_TESTS=1` is set. CI always runs them.
