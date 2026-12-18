from datetime import UTC, datetime, timedelta

import pytest

from grid_ingest.checks import check_region
from grid_ingest.eia import DATASETS, Reading

START = datetime(2026, 11, 1, tzinfo=UTC)
END = START + timedelta(hours=24)


def at(hour):
    return START + timedelta(hours=hour)


@pytest.fixture
def fetched():
    """A clean day: every series has 24 readings of 100."""
    return {
        name: [Reading(s, at(h), 100.0) for h in range(24) for s in dataset.series.values()]
        for name, dataset in DATASETS.items()
    }


def check(fetched, stored=None, region="CAISO"):
    return check_region(region, fetched, stored or {}, START, END)


def put(fetched, dataset, hour, value, series=None):
    """Replace one reading."""
    series = series or dataset
    rows = fetched[dataset]
    index = next(i for i, r in enumerate(rows) if (r.series, r.hour_utc) == (series, at(hour)))
    rows[index] = Reading(series, at(hour), value)


def test_clean_data_passes(fetched):
    clean, findings = check(fetched, stored={("demand", at(0)): 100.0})

    assert findings == []
    assert len(clean) == 8 * 24


def test_missing_hour(fetched):
    fetched["demand"] = [r for r in fetched["demand"] if r.hour_utc != at(5)]
    put(fetched, "demand_forecast", 6, None)

    _, findings = check(fetched)

    assert [(f.error_type, f.series, f.hour_utc, f.detail["reason"]) for f in findings] == [
        ("missing_hour", "demand", at(5), "absent"),
        ("missing_hour", "demand_forecast", at(6), "empty"),
    ]


def test_duplicate_hour_is_reported_and_not_stored(fetched):
    fetched["demand"].append(Reading("demand", at(5), 90.0))

    clean, [finding] = check(fetched)

    assert (finding.error_type, finding.detail["values"]) == ("duplicate_hour", [100.0, 90.0])
    assert ("demand", at(5)) not in {(r.series, r.hour_utc) for r in clean}


# EIA's real local-time labels for CAISO on Nov 1, 2026, when 1 AM happened twice.
FALL_BACK = ["2026-11-01T00-07", "2026-11-01T01-07", "2026-11-01T01-08", "2026-11-01T02-08"]


@pytest.mark.parametrize(
    ("to_utc", "duplicates"),
    [
        (lambda label: datetime.fromisoformat(label + ":00").astimezone(UTC), []),
        (lambda label: datetime.fromisoformat(label[:13]).replace(tzinfo=UTC), [at(1)]),
    ],
    ids=["offset kept", "offset dropped"],
)
def test_fall_back_day(to_utc, duplicates):
    readings = [Reading("demand", to_utc(label), 100.0) for label in FALL_BACK]

    _, findings = check({"demand": readings})

    assert [f.hour_utc for f in findings if f.error_type == "duplicate_hour"] == duplicates


@pytest.mark.parametrize("value", [0.0, -5.0])
@pytest.mark.parametrize("series", ["demand", "demand_forecast"])
def test_impossible_value_is_reported_and_not_stored(fetched, series, value):
    put(fetched, series, 5, value)

    clean, [finding] = check(fetched)

    assert (finding.error_type, finding.series) == ("impossible_value", series)
    assert (series, at(5)) not in {(r.series, r.hour_utc) for r in clean}


def test_negative_generation_is_normal(fetched):
    put(fetched, "generation", 5, -65.0, series="generation_solar")

    assert check(fetched)[1] == []


@pytest.mark.parametrize(
    ("demand", "flagged"), [(140, False), (141, True), (60, False), (59, True)]
)
def test_outlier_is_more_than_40_percent_off_forecast(fetched, demand, flagged):
    put(fetched, "demand", 5, float(demand))

    clean, findings = check(fetched)

    assert [f.error_type for f in findings] == (["outlier"] if flagged else [])
    assert Reading("demand", at(5), demand) in clean


def test_revised_value_is_reported_and_stored(fetched):
    clean, [finding] = check(fetched, stored={("demand", at(5)): 95.0})

    assert finding.error_type == "revised_value"
    assert (finding.detail["old"], finding.detail["new"]) == (95.0, 100.0)
    assert Reading("demand", at(5), 100.0) in clean


def test_unreported_series_is_not_a_gap(fetched):
    fetched["generation"] = [r for r in fetched["generation"] if r.series != "generation_coal"]

    assert check(fetched, region="ISO-NE")[1] == []
    assert len(check(fetched, region="PJM")[1]) == 24


def test_dataset_that_failed_to_load_is_not_checked(fetched):
    del fetched["demand"]

    assert check(fetched)[1] == []


def test_finding_includes_nearby_hours(fetched):
    put(fetched, "demand", 1, -1.0)

    _, [finding] = check(fetched)

    nearby = finding.detail["nearby"]
    assert list(nearby) == [at(h).isoformat() for h in range(5)]  # cut off at the window start
    assert nearby[at(1).isoformat()] == [-1.0]
