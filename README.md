# Grid Ingest + Triage

[![CI](https://github.com/dkparker17/grid-ingest-triage/actions/workflows/ci.yml/badge.svg)](https://github.com/dkparker17/grid-ingest-triage/actions/workflows/ci.yml)

A Python service that pulls hourly data for seven U.S. power-grid operators from the EIA Open Data API into PostgreSQL. It uses Claude to triage the errors it finds.

**Status:** loads demand, forecast and generation by fuel, retries failed requests, and checks the data for missing hours, duplicates, impossible values, outliers and revisions. Claude then sorts each group of errors by cause, owner and severity, with a suggested fix. A GitHub Actions job runs it every night against a hosted Postgres database on Neon.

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

Leave out `--date` to load everything since the last successful run.

## API

Interactive docs are at http://localhost:8000/docs.

| Endpoint | What it does |
| --- | --- |
| `POST /ingest` | Starts a run in the background. Body: `{}` or `{"date": "2026-12-17"}` |
| `GET /runs` | Recent runs, newest first |
| `GET /errors?severity=high` | Detected problems with Claude's triage. Also filters by `region` and `run_id` |
| `GET /grid/{region}?start=&end=` | Stored hourly values for a region, up to 31 days at a time |
| `GET /health` | Checks the API and database |

The API has no login, so Docker Compose only exposes it to your own machine.

## Nightly run

`.github/workflows/nightly.yml` runs at 12:23 UTC, or by hand from the Actions tab. It needs three repository secrets: `EIA_API_KEY`, `ANTHROPIC_API_KEY` and `NEON_DATABASE_URL`. If a night is missed, the next run catches up, going back as far as 14 days.

## Develop

```
python -m venv .venv
.venv\Scripts\activate        # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest
```

Tests that need Postgres are skipped unless `RUN_DB_TESTS=1` is set. CI always runs them.
