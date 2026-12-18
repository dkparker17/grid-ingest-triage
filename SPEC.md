# Grid Ingest + Triage: Spec

## Overview

A containerized Python service that pulls hourly power-grid data for the seven major U.S. grid operators from the U.S. Energy Information Administration's API, stores it in PostgreSQL, catches every failure, and uses the Claude API to sort each error into a category with a suggested next step. It serves the results through its own REST API.

**Done means:** a public repo with a nightly sync, a triage report, passing tests and a README.

## Scenario and API

**Meridian Grid Analytics**, a fictional national energy analytics firm, needs clean hourly data every morning on the seven U.S. regional grid operators: CAISO, ERCOT, ISO-NE, MISO, NYISO, PJM and SPP. The service pulls it from the **EIA Open Data API v2** (the Hourly Electric Grid Monitor, form EIA-930).

- **Why this API:** it's free with a key, it's real and messy, and it's federal data used across the energy industry. [EIA's docs](https://www.eia.gov/opendata/documentation.php) require a free personal key passed as `api_key`.
- **Datasets pulled per region:** hourly demand, day-ahead demand forecast, and net generation by fuel type (gas, wind, solar, coal, nuclear, hydro).
- **Scale:** 7 regions × 3 datasets × 24 hours, plus a 48-hour lookback each night. Regions span three time zones, which makes the timezone and DST checks matter.
- **Output:** PostgreSQL tables for `grid_hourly`, `ingest_runs`, `api_calls` and `errors`, exposed through FastAPI endpoints.
- **Fault injection:** a `--chaos` flag simulates failures so every error path gets exercised and tested. On its own it injects every type the run can survive; `--chaos expired_key` tests the one that stops the run. Chaos runs never write to `grid_hourly`, so injected values can't be mistaken for real ones.

## Errors it handles

The service handles twelve error types in four groups. Simple rules handle the obvious ones, and the AI triage step handles everything that needs judgment. Time-series data problems are the core of this project.

| Error | Group | Example | Handled by |
| --- | --- | --- | --- |
| Timeout / connection reset | Transport | No response in 10 s | Rule: retry 3x with backoff |
| HTTP 429 rate limit | Transport | Too many requests | Rule: wait, then retry |
| HTTP 5xx | Transport | 500, 503 from EIA | Rule: retry; AI triage if it persists |
| Missing or invalid API key | Auth | 403 on every call | Rule: stop the run, alert |
| Bad route or facet | Request | A typo'd `respondent`: EIA answers 200 with zero rows | AI triage |
| Truncated page | Pagination | Response hits the row cap, more data exists | Rule: page with `offset` |
| Malformed response / schema drift | Response | Missing `data` key, value that isn't a number (EIA always sends numbers as strings) | AI triage |
| Missing hours | Data | Gap in the hourly series | AI triage |
| Duplicate hour | Data | Two rows for 1 AM on the DST fall-back day, if local times lose their UTC offset | AI triage |
| Impossible value | Data | Negative or zero demand (slightly negative generation is normal) | AI triage |
| Outlier | Data | Demand 40% off the day-ahead forecast | AI triage |
| Revised history | Data | A past hour's value changed since the last run | AI triage |

## How the AI triage works

Each error that needs judgment goes to Claude Haiku once, along with the request, the response (or exception) and the surrounding hours of data. Claude must answer in a fixed JSON shape, and Pydantic validates it before anything is saved. For example, a duplicate 1 AM on the first Sunday of November should come back as `owner: our_code` (a timezone handling bug), not as bad source data.

```json
{
  "category": "transport | request | response | data",
  "root_cause": "one sentence",
  "owner": "our_code | upstream_api | source_data | transient",
  "severity": "low | medium | high",
  "suggested_fix": "one or two sentences",
  "confidence": 0.0
}
```

- **Dedupe first:** errors are grouped by a signature (type + status code + field), so 40 identical 503s or 24 missing hours cost one Claude call, not dozens.
- **Fallback:** if Claude is unreachable or returns invalid JSON, the error is saved as `untriaged` and the run keeps going.
- **Human check:** anything below 0.7 confidence is flagged for review in the report.
- **Cost guard:** a per-run cap on Claude calls (for example 50), logged with token counts.

## Pipeline and stack

1. Work out the hours to fetch since the last successful run, plus a 48-hour lookback to catch revisions.
2. Call EIA for each region and dataset, paging with `offset`, and log every request and response to `api_calls`.
3. Apply the rules: retry timeouts, 429s and 5xx with exponential backoff, and stop the run on an auth failure.
4. Validate each row with Pydantic, convert to UTC, and run the data checks (gaps, duplicates, impossible values, outliers against forecast, revisions).
5. Upsert clean rows into `grid_hourly`, group the remaining errors by signature, and send one example per group to Claude for triage.
6. Serve everything through FastAPI: `POST /ingest`, `GET /runs`, `GET /errors?severity=high`, `GET /grid/{region}?start=&end=`, `GET /health`. The auto-generated Swagger page is the demo.
7. Publish a public status page after each nightly run: whether it worked, demand against forecast for each region, and recent problems with Claude's diagnosis. It is a static file on GitHub Pages, so it exposes no keys and no database.

**Stack:** Python, FastAPI, httpx, tenacity, Pydantic, PostgreSQL, SQLAlchemy + Alembic, Anthropic Python SDK, Docker Compose, pytest + respx (mocked HTTP), ruff.

**Runs on:** Docker Compose locally (`docker compose up` starts the API and Postgres). GitHub Actions has two workflows: CI on every push (ruff + pytest) and a nightly scheduled ingest, with the EIA key, Claude key and database URL stored as repository secrets. The nightly run writes to a hosted Postgres database on Neon, because GitHub's runners keep nothing between runs.

## Build plan

Each phase ends with a check to run before moving on.

**Phase 0: Setup**

- [x] Register for the free EIA API key and wait for the email
- [x] Create a Claude Console account with API credit and generate an API key
- [x] Install Docker Desktop and confirm `docker --version` works
- [x] Create the public repo `grid-ingest-triage`, clone it, add `.gitignore` (including `.env`) and a `.env` with both keys
- [x] Save this spec as SPEC.md in the repo

*Done when:* both keys are in `.env` and the empty repo is on GitHub.

**Phase 1: Foundation**

- [x] Project skeleton: `pyproject.toml`, `src/` layout, ruff, pytest
- [x] `docker-compose.yml` with two services: Postgres and the FastAPI app
- [x] SQLAlchemy models and a first Alembic migration for `grid_hourly`, `ingest_runs`, `api_calls`, `errors`
- [x] A `GET /health` endpoint that also checks the database connection
- [x] A CI workflow that runs ruff and pytest on every push

*Done when:* `docker compose up` starts cleanly, `/health` returns OK, and the CI badge is green.

**Phase 2: Fetching data**

- [x] An EIA client with httpx that fetches one day of demand for one region
- [x] Paging with `offset` so large requests never get cut off
- [x] Log every request and response to `api_calls`
- [x] Expand to all 7 regions × 3 datasets, convert times to UTC, and upsert into `grid_hourly`
- [x] A command-line entry point: `python -m grid_ingest run --date YYYY-MM-DD`

*Done when:* one run loads yesterday for all seven regions and re-running it creates no duplicates.

**Phase 3: Handling failures**

- [x] tenacity retries with backoff for timeouts, 429s and 5xx
- [x] Stop the whole run on a 403 (bad or missing key) and record why in `ingest_runs`
- [x] The `--chaos` flag that randomly injects each failure type
- [x] One respx test per failure type

*Done when:* a `--chaos` run finishes without crashing and every injected failure shows up in the logs.

**Phase 4: Data checks**

- [x] Checks for missing hours, duplicate hours, negative or zero values, outliers against the forecast, and revised history (using the 48-hour lookback)
- [x] Every failed check writes a row to `errors` with an error signature
- [x] Test fixtures that include the Nov 1, 2026 fall-back day, so the DST duplicate is caught

*Done when:* the tests prove each check catches its error and passes clean data.

**Phase 5: AI triage**

- [x] Group open errors by signature and pick one example per group
- [x] Write the triage prompt and the Pydantic model for Claude's JSON reply
- [x] Call Claude Haiku with a per-run cap; save results; mark anything under 0.7 confidence for review
- [x] Fallback: if Claude fails or replies badly, save the error as untriaged and keep going
- [x] Tests with a mocked Claude client, then one real run to sanity-check the answers

*Done when:* a `--chaos` run ends with every error triaged or clearly marked untriaged, for a few cents.

**Phase 6: API and automation**

- [x] Endpoints: `POST /ingest`, `GET /runs`, `GET /errors?severity=`, `GET /grid/{region}?start=&end=`
- [x] A nightly GitHub Actions workflow, with the EIA and Claude keys stored as repository secrets
- [x] Trigger it once by hand to confirm it works

*Done when:* the Swagger page at `/docs` answers every endpoint and the scheduled workflow has one green run.

**Phase 7: Polish**

- [x] README: what it does, an architecture sketch, setup steps, a sample `/errors` response, test count
- [x] Screenshots of the Swagger page and a triage result

*Done when:* a stranger could clone the repo and get it running from the README alone.

## Definition of done

- [x] `docker compose up` brings up the API and database from a clean clone
- [x] Nightly GitHub Actions ingest succeeds against the live EIA API; CI passes on every push
- [x] A `--chaos` run hits all twelve error types and every one is logged and handled
- [x] Pytest suite covers retries, paging, data checks, triage parsing and the fallback (no live API or Claude calls in tests)
- [x] README with an architecture sketch, sample `/errors` output and setup steps
