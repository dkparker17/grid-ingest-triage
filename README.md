# Grid Ingest + Triage

[![CI](https://github.com/dkparker17/grid-ingest-triage/actions/workflows/ci.yml/badge.svg)](https://github.com/dkparker17/grid-ingest-triage/actions/workflows/ci.yml)

A Python service that pulls hourly data for seven U.S. power-grid operators from the EIA Open Data API into PostgreSQL. It uses Claude to triage the errors it finds.

**Status:** loads demand, forecast and generation by fuel, retries failed requests, and checks the data for missing hours, duplicates, impossible values, outliers and revisions. Claude then sorts each group of errors by cause, owner and severity, with a suggested fix. The API endpoints and nightly run are next.

## Run it

Needs Docker.

```
cp .env.example .env
docker compose up --build
```

Then open http://localhost:8000/health or http://localhost:8000/docs.

To load a day of data (and recheck the two days before it), add a free [EIA API key](https://www.eia.gov/opendata/) to `.env`, then:

```
docker compose up -d
docker compose exec api python -m grid_ingest run --date 2026-12-17
```

Add `--chaos` to inject failures (timeouts, rate limits, outages, malformed replies, bad data and more) and watch the run handle them. Chaos runs never change the stored grid data. `--chaos expired_key` shows a rejected key stopping the run.

Triage needs an [Anthropic API key](https://platform.claude.com/) in `.env`. Each group of similar errors costs one Claude Haiku call, well under a cent, with at most 50 calls per run. Without a key, errors are saved as `untriaged` and tried again on the next run.

## Develop

```
python -m venv .venv
.venv\Scripts\activate        # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest
```

Tests that need Postgres are skipped unless `RUN_DB_TESTS=1` is set. CI always runs them.
