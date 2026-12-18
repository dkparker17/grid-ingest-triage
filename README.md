# Grid Ingest + Triage

[![CI](https://github.com/dkparker17/grid-ingest-triage/actions/workflows/ci.yml/badge.svg)](https://github.com/dkparker17/grid-ingest-triage/actions/workflows/ci.yml)
[![Nightly ingest](https://github.com/dkparker17/grid-ingest-triage/actions/workflows/nightly.yml/badge.svg)](https://github.com/dkparker17/grid-ingest-triage/actions/workflows/nightly.yml)

**A service that loads hourly power-grid data for seven U.S. grid operators every night, catches what goes wrong, and uses Claude to explain each problem and suggest a fix.**

**Live status page:** [dkparker17.github.io/grid-ingest-triage](https://dkparker17.github.io/grid-ingest-triage/), rebuilt after every nightly run

`Python` · `FastAPI` · `PostgreSQL` · `Docker` · `GitHub Actions` · `Claude API` · `pytest` · built with Claude Code

![A forecast error found in live data and diagnosed by Claude](docs/screenshots/triage.png)
*A real problem from live data: the New York operator's forecast was published as zero for 17 hours. Everything from `category` down is Claude's diagnosis, apart from the `needs_review` flag.*

## The problem

**Meridian Grid Analytics**, a made-up energy analytics firm, needs clean hourly data every morning for CAISO, ERCOT, ISO-NE, MISO, NYISO, PJM and SPP. The source is the U.S. Energy Information Administration's [Open Data API](https://www.eia.gov/opendata/). It is free and public, and like most real data it has timeouts, gaps and values that can't be right.

Someone has to notice those problems, work out whose fault they are and decide what to do. This service does the first pass.

## How it works

```mermaid
flowchart LR
    cron["Nightly GitHub Actions job<br/>or POST /ingest"] --> fetch["Fetch<br/>paging, retries"]
    eia[("EIA API")] --> fetch
    fetch --> check["Check<br/>gaps, duplicates,<br/>impossible values,<br/>outliers, revisions"]
    check -->|usable values| grid[("grid_hourly")]
    check -->|problems| errors[("errors")]
    fetch -->|failed requests| errors
    errors -->|one call per group| claude["Claude Haiku"]
    claude -->|cause, owner,<br/>severity, fix| errors
    grid --> api["FastAPI"]
    errors --> api
    grid --> page["Public status page"]
    errors --> page
```

1. **Fetch** demand, day-ahead forecast and generation by fuel for each region. Timeouts, rate limits and server errors are retried with backoff. Every request is logged.
2. **Check** each hour. Duplicate and impossible values are reported, not stored. Outliers and revisions are stored and reported, because they may be right.
3. **Triage** the problems. Similar errors are grouped so each group costs one Claude call, and the answer is validated before it is saved.
4. **Serve** the data and the diagnoses through a REST API.

If a night is missed, the next run picks up from the last success, going back as far as 14 days.

## What it found in real data

| Where | Problem |
| --- | --- |
| CAISO and PJM, Nov 1, 2026 | Day-ahead forecast missing for 25 hours in a row: exactly the local day the clocks went back |
| NYISO, Nov 18, 2026 | Forecast published as zero for 17 hours |
| PJM, Nov 2, 2026 | One hour missing for all six fuels |
| CAISO, Dec 15–16, 2026 | Six hours of demand more than 40% off the forecast |

Claude connected the first gap to the clock change by itself.

## Errors it handles

| Group | Errors | Response |
| --- | --- | --- |
| Connection | Timeout or dropped connection, rate limit (429), server error (5xx) | Retry 3 times, then triage |
| API key | Missing or rejected key | Stop the run |
| Request and response | Bad request, mistyped region, missing rows, malformed reply | Triage |
| Data | Missing hour, duplicate hour, impossible value, outlier, revised value | Triage |

`--chaos` injects these failures on purpose to prove the service survives them.

## Run it

You need [Docker](https://www.docker.com/products/docker-desktop/) and a free [EIA API key](https://www.eia.gov/opendata/). An [Anthropic API key](https://platform.claude.com/) is optional: without one, errors are saved as `untriaged`.

```
git clone https://github.com/dkparker17/grid-ingest-triage.git
cd grid-ingest-triage
cp .env.example .env
```

Put your keys in `.env`, then:

```
docker compose up --build -d
docker compose exec api python -m grid_ingest run --date 2026-11-18
```

That loads Nov 18 and the two days before it, including the zero forecasts in the screenshot. Open http://localhost:8000/docs to explore the results.

| Command option | What it does |
| --- | --- |
| `--date 2026-11-18` | Loads that UTC day and the 48 hours before it, to catch revised values |
| no `--date` | Loads everything since the last successful run |
| `--chaos` | Injects every failure the run should survive. Never changes the stored grid data |
| `--chaos expired_key` | Shows a rejected key stopping the run |

Each Claude call costs well under a cent, with at most 50 per run.

## API

![API endpoints](docs/screenshots/api-docs.png)

| Endpoint | What it does |
| --- | --- |
| `POST /ingest` | Starts a run in the background. Body: `{}` or `{"date": "2026-12-17"}` |
| `GET /runs` | Recent runs, newest first |
| `GET /errors?severity=high` | Problems with Claude's triage. Also filters by `region` and `run_id` |
| `GET /grid/{region}?start=&end=` | Stored hourly values, up to 31 days at a time |
| `GET /health` | Checks the API and database |

A sample from `GET /errors?region=NYISO&limit=1`, shortened:

```json
{
  "error_type": "impossible_value",
  "region": "NYISO",
  "series": "demand_forecast",
  "hour_utc": "2026-11-18T23:00:00Z",
  "category": "data",
  "root_cause": "NYISO published a demand_forecast of exactly 0.0 for 17 consecutive UTC hours ...",
  "owner": "source_data",
  "severity": "medium",
  "suggested_fix": "Check whether NYISO or EIA has since corrected the NYISO demand_forecast ...",
  "confidence": 0.8,
  "needs_review": false
}
```

The API has no login, so Docker Compose only exposes it to your own machine.

## Design choices

- **Rules first, AI second.** Code handles anything with a known answer, such as retrying a timeout. Claude only sees what needs judgment.
- **The AI can fail safely.** If Claude is down or its answer doesn't fit the schema, the data still loads and the next run tries those errors again. Answers below 0.7 confidence are flagged for a person.
- **Its answers were checked.** The prompt was tuned against errors with known causes. Severity and confidence can still vary a little between runs, so treat them as a first opinion.
- **Everything is UTC.** Regions span three time zones, and local times repeat an hour each November.

## Tests

110 tests cover retries, paging, the data checks, triage, the API, the status page and the chaos mode. They use a real Postgres database but never call EIA or Claude.

```
python -m venv .venv
.venv\Scripts\activate        # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
ruff check .
pytest
```

Tests that need Postgres are skipped unless `RUN_DB_TESTS=1` is set and the Compose database is running and migrated. CI runs all of them on every push.

## Nightly run

[`nightly.yml`](.github/workflows/nightly.yml) runs at 12:23 UTC, or by hand from the Actions tab, and writes to a hosted Postgres database on Neon. It then publishes a [status page](https://dkparker17.github.io/grid-ingest-triage/) to GitHub Pages: a plain HTML file with no keys and no connection to the database. To preview it locally, run `python -m grid_ingest report` and open `site/index.html`.

In a fork, set **Settings → Pages → Source** to **GitHub Actions** and add three repository secrets: `EIA_API_KEY`, `ANTHROPIC_API_KEY` and `NEON_DATABASE_URL`.

## Layout

```
src/grid_ingest/
  eia.py        EIA client: paging, retries, typed errors
  checks.py     data checks (no database or network)
  ingest.py     loads a run and records its errors
  triage.py     Claude prompt, validation and fallback
  pipeline.py   chooses the hours, then runs the steps in order
  api.py        FastAPI endpoints
  report.py     builds the public status page
  chaos.py      fault injection
migrations/     Alembic database migrations
tests/
```

The full specification is in [SPEC.md](SPEC.md).
