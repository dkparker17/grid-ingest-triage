"""Client for the EIA Open Data API v2 (hourly grid monitor, form EIA-930)."""

import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, NamedTuple

import httpx
from pydantic import AliasChoices, BaseModel, BeforeValidator, Field, ValidationError

from grid_ingest.models import ApiCall

BASE_URL = "https://api.eia.gov/v2/electricity/rto"
PAGE_SIZE = 5000  # EIA's maximum rows per response
HOUR_FORMAT = "%Y-%m-%dT%H"

# Our region name -> EIA's respondent code
REGIONS = {
    "CAISO": "CISO",
    "ERCOT": "ERCO",
    "ISO-NE": "ISNE",
    "MISO": "MISO",
    "NYISO": "NYIS",
    "PJM": "PJM",
    "SPP": "SWPP",
}


@dataclass(frozen=True)
class Dataset:
    route: str
    facet: str
    series: dict[str, str]  # EIA's code -> our series name


DATASETS = {
    "demand": Dataset("region-data", "type", {"D": "demand"}),
    "demand_forecast": Dataset("region-data", "type", {"DF": "demand_forecast"}),
    "generation": Dataset(
        "fuel-type-data",
        "fueltype",
        {
            "NG": "generation_gas",
            "WND": "generation_wind",
            "SUN": "generation_solar",
            "COL": "generation_coal",
            "NUC": "generation_nuclear",
            "WAT": "generation_hydro",
        },
    ),
}


class EiaError(Exception):
    """A request to EIA failed. The message never contains the API key."""


class Reading(NamedTuple):
    series: str
    hour_utc: datetime
    value_mwh: float | None


def _parse_hour(value: str) -> datetime:
    return datetime.strptime(value, HOUR_FORMAT).replace(tzinfo=UTC)


class _Row(BaseModel):
    period: Annotated[datetime, BeforeValidator(_parse_hour)]
    code: str = Field(validation_alias=AliasChoices("fueltype", "type"))
    # EIA sends numbers as strings; Pydantic converts them.
    value: float | None = Field(allow_inf_nan=False)


class _Page(BaseModel):
    total: int
    data: list[_Row]


class _Envelope(BaseModel):
    response: _Page


class EiaClient:
    def __init__(self, http: httpx.Client, api_key: str, on_call: Callable[[ApiCall], None]):
        self._http = http
        self._api_key = api_key
        self._on_call = on_call

    def fetch(
        self, region: str, dataset: str, start: datetime, end: datetime
    ) -> Iterator[list[Reading]]:
        """Yield pages of readings for the UTC hours from start up to, not including, end."""
        spec = DATASETS[dataset]
        offset = 0
        while True:
            params = {
                "frequency": "hourly",  # UTC; "local-hourly" would be local time
                "data[0]": "value",
                "facets[respondent][]": REGIONS[region],
                f"facets[{spec.facet}][]": list(spec.series),
                "start": start.strftime(HOUR_FORMAT),
                "end": (end - timedelta(hours=1)).strftime(HOUR_FORMAT),  # EIA includes the end
                # A fixed order stops rows moving between pages.
                "sort[0][column]": "period",
                "sort[0][direction]": "asc",
                "sort[1][column]": spec.facet,
                "sort[1][direction]": "asc",
                "offset": offset,
                "length": PAGE_SIZE,
            }
            page = self._get(region, dataset, f"{BASE_URL}/{spec.route}/data/", params)
            if page.data:
                yield [Reading(spec.series[r.code], r.period, r.value) for r in page.data]
            offset += len(page.data)
            if offset >= page.total:
                return
            if not page.data:
                raise EiaError(f"{region} {dataset}: got {offset} of {page.total} rows")

    def _get(self, region: str, dataset: str, url: str, params: dict[str, Any]) -> _Page:
        call = ApiCall(region=region, dataset=dataset, url=url, params=params)
        started = time.monotonic()
        # httpx errors include the full URL, key and all, so they are never re-raised or chained.
        failure = None
        try:
            response = self._http.get(url, params={**params, "api_key": self._api_key})
            call.status_code = response.status_code
            call.response_body = response.text.replace(self._api_key, "[redacted]")
        except httpx.HTTPError as exc:
            call.exception = failure = type(exc).__name__
        call.duration_ms = round((time.monotonic() - started) * 1000)
        self._on_call(call)

        if failure:
            raise EiaError(f"{region} {dataset}: {failure}")
        if not response.is_success:
            raise EiaError(f"{region} {dataset}: HTTP {response.status_code}")
        try:
            return _Envelope.model_validate_json(call.response_body).response
        except ValidationError as exc:
            raise EiaError(f"{region} {dataset}: unexpected response shape") from exc
