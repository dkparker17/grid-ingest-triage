"""Build the public status page: one static HTML file describing recent runs.

Everything on it is public, so it shows our own wording for a failed run, never the raw error.
"""

import math
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import groupby
from typing import Any

from jinja2 import Environment, PackageLoader
from markupsafe import Markup, escape
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from grid_ingest.eia import REGIONS
from grid_ingest.models import ApiCall, Error, GridHourly, IngestRun

CHART_HOURS = 72
PROBLEM_DAYS = 14
MAX_PROBLEMS = 8
RUNS_SHOWN = 7

# Chart drawing area, in SVG units
WIDTH, HEIGHT, LEFT, RIGHT, TOP, BOTTOM = 360, 170, 34, 6, 10, 22

PLACES = {
    "CAISO": "California",
    "ERCOT": "Texas",
    "ISO-NE": "New England",
    "MISO": "Midwest and South",
    "NYISO": "New York",
    "PJM": "Mid-Atlantic and Ohio Valley",
    "SPP": "Central Plains",
}
HEADLINES = {
    "succeeded": "The last run loaded all seven regions",
    "partial": "The last run could not load everything",
    "failed": "The last run stopped early",
}
PROBLEMS = {
    "connection": "EIA did not answer",
    "rate_limit": "EIA refused requests for coming too fast",
    "server_error": "EIA's server failed",
    "auth": "EIA rejected the API key",
    "bad_request": "EIA rejected a request",
    "empty_response": "EIA sent no data",
    "truncated_page": "EIA sent part of the data",
    "malformed_response": "EIA's reply could not be read",
    "missing_hour": "Hours missing",
    "duplicate_hour": "Two values for the same hour",
    "impossible_value": "Impossible values",
    "outlier": "Demand far from the forecast",
    "revised_value": "EIA changed past values",
}
SERIES = {"demand": "demand", "demand_forecast": "demand forecast"}
OWNERS = {
    "our_code": "This service",
    "upstream_api": "EIA's API",
    "source_data": "The published data",
    "transient": "Probably a temporary glitch",
}
# Most urgent first. Undiagnosed problems rank above low ones because they might be serious.
SEVERITY_ORDER = {"high": 0, "medium": 1, None: 2, "low": 3}


@dataclass
class Problem:
    kind: str
    title: str
    regions: str
    when: str | None
    severity: str | None
    root_cause: str | None
    suggested_fix: str | None
    owner: str | None
    confidence: int | None
    needs_review: bool


def build_page(session: Session, now: datetime) -> str:
    return render(collect(session, now))


def render(content: dict[str, Any]) -> str:
    environment = Environment(
        loader=PackageLoader("grid_ingest"), autoescape=True, trim_blocks=True, lstrip_blocks=True
    )
    environment.filters["code"] = format_code
    environment.filters["day"] = lambda value: f"{value:%b} {value.day}"
    return environment.get_template("status.html").render(content)


def format_code(text: str) -> Markup:
    """Show `backticked` text as code. Everything is escaped, since Claude wrote it."""
    parts = text.split("`")
    if len(parts) % 2 == 0:  # an unmatched backtick
        return escape(text)
    return Markup("").join(
        Markup("<code>{}</code>").format(part) if index % 2 else escape(part)
        for index, part in enumerate(parts)
    )


def collect(session: Session, now: datetime) -> dict[str, Any]:
    real_runs = select(IngestRun).where(IngestRun.chaos.is_(False), IngestRun.status != "running")
    runs = session.scalars(real_runs.order_by(IngestRun.id.desc()).limit(RUNS_SHOWN)).all()
    if not runs:
        return {"now": now, "run": None}
    run = runs[0]
    start, end = run.window_end - timedelta(hours=CHART_HOURS), run.window_end

    problems = find_problems(session, now)
    shown = [p for p in problems if p.severity != "low"][:MAX_PROBLEMS]
    calls, retries = session.execute(
        select(func.count(), func.count().filter(ApiCall.attempt > 1)).where(
            ApiCall.run_id == run.id
        )
    ).one()
    return {
        "now": now,
        "run": run,
        "headline": HEADLINES[run.status],
        "last_day": run.window_end - timedelta(hours=1),
        "calls": calls,
        "retries": retries,
        "new_problems": session.scalar(
            select(func.count(func.distinct(Error.signature))).where(Error.run_id == run.id)
        ),
        "regions": [describe_region(session, region, start, end) for region in REGIONS],
        "chart_start": start,
        "chart_days": [start + timedelta(days=n) for n in range(CHART_HOURS // 24)],
        "problems": shown,
        "other_problems": Counter(p.kind for p in problems if p not in shown).most_common(),
        "problem_days": PROBLEM_DAYS,
        "runs": runs,
    }


def find_problems(session: Session, now: datetime) -> list[Problem]:
    """One entry per group of errors that were triaged together, most urgent first."""
    errors = session.scalars(
        select(Error)
        .join(Error.run)
        .where(
            IngestRun.chaos.is_(False),
            Error.detected_at > now - timedelta(days=PROBLEM_DAYS),
        )
        .order_by(Error.run_id.desc(), Error.signature, Error.id)
    ).all()
    groups = [list(g) for _, g in groupby(errors, lambda e: (e.run_id, e.signature))]
    problems = [describe_problem(group) for group in groups]
    return sorted(problems, key=lambda p: SEVERITY_ORDER[p.severity])  # stable: newest first


def describe_problem(group: list[Error]) -> Problem:
    first = group[0]
    title = kind = PROBLEMS.get(first.error_type, "Unknown problem")
    if first.series and first.error_type != "outlier":
        series = SERIES.get(first.series) or first.series.replace("generation_", "") + " generation"
        title = f"{title}: {series}"
    hours = sorted(error.hour_utc for error in group if error.hour_utc)
    when = None
    if hours:
        count = len(set(hours))
        when = f"{count} hour{'s' if count > 1 else ''}, {hours[0]:%b} {hours[0].day}"
        if hours[-1].date() != hours[0].date():
            when += f" to {hours[-1]:%b} {hours[-1].day}"
    return Problem(
        kind=kind,
        title=title,
        regions=", ".join(dict.fromkeys(PLACES.get(e.region, "All regions") for e in group)),
        when=when,
        severity=first.severity,
        root_cause=first.root_cause,
        suggested_fix=first.suggested_fix,
        owner=OWNERS.get(first.owner),
        confidence=None if first.confidence is None else round(first.confidence * 100),
        needs_review=first.needs_review,
    )


def describe_region(
    session: Session, region: str, start: datetime, end: datetime
) -> dict[str, Any]:
    """Demand and forecast for one region, in gigawatts, ready to draw."""
    values: dict[str, dict[datetime, float]] = {"demand": {}, "demand_forecast": {}}
    rows = session.execute(
        select(GridHourly.series, GridHourly.hour_utc, GridHourly.value_mwh).where(
            GridHourly.region == region,
            GridHourly.series.in_(values),
            GridHourly.hour_utc >= start,
            GridHourly.hour_utc < end,
        )
    )
    for series, hour, value in rows:
        values[series][hour] = value / 1000
    flagged = session.scalars(
        select(Error.hour_utc)
        .distinct()
        .join(Error.run)
        .where(
            IngestRun.chaos.is_(False),
            Error.region == region,
            Error.error_type != "revised_value",
            Error.hour_utc >= start,
            Error.hour_utc < end,
        )
    ).all()
    hours = [start + timedelta(hours=n) for n in range(CHART_HOURS)]
    demand = [values["demand"].get(hour) for hour in hours]
    forecast = [values["demand_forecast"].get(hour) for hour in hours]
    misses = [abs(d - f) / f for d, f in zip(demand, forecast, strict=True) if d is not None and f]
    known = [value for value in demand if value is not None]
    return {
        "code": region,
        "place": PLACES[region],
        "flagged": len(flagged),
        "peak": max(known, default=None),
        "low": min(known, default=None),
        "miss": round(100 * sum(misses) / len(misses)) if misses else None,
        "chart": draw_chart(demand, forecast, [hour in flagged for hour in hours]),
    }


def draw_chart(
    demand: list[float | None], forecast: list[float | None], flagged: list[bool]
) -> dict[str, Any] | None:
    """Work out the line paths and axis labels. None if there is nothing to draw."""
    known = [value for value in demand + forecast if value is not None]
    if not known:
        return None
    ticks = axis_ticks(min(known), max(known))
    low, high = ticks[0], ticks[-1]

    def x(index: float) -> float:
        return round(LEFT + index * (WIDTH - LEFT - RIGHT) / (CHART_HOURS - 1), 1)

    def y(value: float) -> float:
        return round(TOP + (high - value) * (HEIGHT - TOP - BOTTOM) / (high - low), 1)

    def path(values: list[float | None]) -> str:
        parts, pen_down = [], False
        for index, value in enumerate(values):
            if value is None:
                pen_down = False  # leave a gap where data is missing
                continue
            parts.append(f"{'L' if pen_down else 'M'}{x(index)} {y(value)}")
            pen_down = True
        return "".join(parts)

    return {
        "demand": path(demand),
        "forecast": path(forecast),
        # Shade from half an hour before each flagged hour to half an hour after
        "flagged": [
            {"x": x(index - 0.5), "width": round(x(1) - x(0) + 0.1, 1)}
            for index, flag in enumerate(flagged)
            if flag
        ],
        "y_ticks": [{"y": y(tick), "label": f"{tick:g}"} for tick in ticks],
        "x_days": [x(index) for index in range(0, CHART_HOURS, 24)],
        # For the hover readout
        "data": {
            "demand": [v if v is None else round(v, 1) for v in demand],
            "forecast": [v if v is None else round(v, 1) for v in forecast],
            "low": low,
            "high": high,
        },
    }


def axis_ticks(low: float, high: float) -> list[float]:
    """Three to five round numbers that cover the data."""
    rough = max(high - low, 0.1) / 3
    size = 10 ** math.floor(math.log10(rough))
    step = next(size * m for m in (1, 2, 5, 10) if size * m >= rough)
    first, last = math.floor(low / step), math.ceil(high / step)
    return [round(n * step, 6) for n in range(first, max(last, first + 1) + 1)]
