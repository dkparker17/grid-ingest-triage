"""Data checks on one region's readings. Pure functions: no database, no network."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from grid_ingest.eia import DATASETS, Reading

HOUR = timedelta(hours=1)
OUTLIER_THRESHOLD = 0.40  # demand this far from the day-ahead forecast
NEARBY_HOURS = 3  # context saved on each side of a problem, for triage

# Zero or less is impossible for these. Generation can dip below zero: idle plants draw power.
ALWAYS_POSITIVE = {"demand", "demand_forecast"}

# Series a region never reports, so their absence is not a gap.
NOT_REPORTED = {("ISO-NE", "generation_coal")}

Key = tuple[str, datetime]  # series, hour


@dataclass(frozen=True)
class Finding:
    error_type: str
    series: str
    hour_utc: datetime
    detail: dict[str, Any]


def check_region(
    region: str,
    fetched: dict[str, list[Reading]],
    stored: dict[Key, float],
    start: datetime,
    end: datetime,
) -> tuple[list[Reading], list[Finding]]:
    """Return the readings safe to store and the problems found.

    fetched maps each dataset that loaded to its readings. stored holds the values already
    in the database. Outliers and revisions are stored as well as reported, because they may
    be right. Missing, duplicate and impossible values are only reported.
    """
    received: dict[Key, list[float | None]] = defaultdict(list)
    for readings in fetched.values():
        for reading in readings:
            received[reading.series, reading.hour_utc].append(reading.value_mwh)

    hours = [start + n * HOUR for n in range((end - start) // HOUR)]
    clean: dict[Key, float] = {}
    findings: list[Finding] = []

    def report(error_type: str, series: str, hour: datetime, **detail: Any) -> None:
        nearby = {}
        for offset in range(-NEARBY_HOURS, NEARBY_HOURS + 1):
            near = hour + offset * HOUR
            if start <= near < end:
                nearby[near.isoformat()] = received.get((series, near), [])
        findings.append(Finding(error_type, series, hour, {**detail, "nearby": nearby}))

    for dataset in fetched:
        for series in DATASETS[dataset].series.values():
            if (region, series) in NOT_REPORTED and not any(s == series for s, _ in received):
                continue
            for hour in hours:
                sent = received.get((series, hour), [])
                values = [value for value in sent if value is not None]
                if not values:
                    report("missing_hour", series, hour, reason="empty" if sent else "absent")
                elif len(values) > 1:
                    report("duplicate_hour", series, hour, values=values)
                elif series in ALWAYS_POSITIVE and values[0] <= 0:
                    report("impossible_value", series, hour, value=values[0])
                else:
                    clean[series, hour] = values[0]
                    old = stored.get((series, hour))
                    if old is not None and old != values[0]:
                        report("revised_value", series, hour, old=old, new=values[0])

    for hour in hours:
        demand = clean.get(("demand", hour))
        forecast = clean.get(("demand_forecast", hour))
        if demand is None or forecast is None:
            continue
        deviation = (demand - forecast) / forecast
        if abs(deviation) > OUTLIER_THRESHOLD:
            report(
                "outlier",
                "demand",
                hour,
                value=demand,
                forecast=forecast,
                deviation=round(deviation, 3),
            )

    return [Reading(series, hour, value) for (series, hour), value in clean.items()], findings
