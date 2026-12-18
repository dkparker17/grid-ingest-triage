"""Client for the EIA Open Data API v2 (hourly grid monitor, form EIA-930)."""

import logging
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, NamedTuple

import httpx
from pydantic import AliasChoices, BaseModel, BeforeValidator, Field, ValidationError
from tenacity import (
    RetryCallState,
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from grid_ingest.models import ApiCall

# httpx logs full URLs at INFO, which would print the API key.
logging.getLogger("httpx").setLevel(logging.WARNING)

BASE_URL = "https://api.eia.gov/v2/electricity/rto"
PAGE_SIZE = 5000  # EIA's maximum rows per response
HOUR_FORMAT = "%Y-%m-%dT%H"
MAX_ATTEMPTS = 4  # the first try plus three retries
MAX_RETRY_AFTER = 60  # seconds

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

    def __init__(self, message: str, error_type: str, call: ApiCall | None = None):
        super().__init__(message)
        self.error_type = error_type
        self.call = call


class TransientError(EiaError):
    """Worth retrying: no response, a rate limit, or a server error."""

    retry_after: int | None = None


class AuthError(EiaError):
    """EIA rejected the key, so every other request would fail too."""


_backoff = wait_exponential(multiplier=1, max=30)  # 1, 2, 4 seconds


def _wait(state: RetryCallState) -> float:
    retry_after = state.outcome.exception().retry_after
    return _backoff(state) if retry_after is None else min(retry_after, MAX_RETRY_AFTER)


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
            page, call = self._get(region, dataset, f"{BASE_URL}/{spec.route}/data/", params)
            if page.total == 0:
                # What EIA sends for a mistyped region, rather than a 400.
                raise EiaError(f"{region} {dataset}: no rows returned", "empty_response", call)
            if page.data:
                yield [Reading(spec.series[r.code], r.period, r.value) for r in page.data]
            offset += len(page.data)
            if offset >= page.total:
                return
            if not page.data:
                message = f"{region} {dataset}: got {offset} of {page.total} rows"
                raise EiaError(message, "truncated_page", call)

    def _get(
        self, region: str, dataset: str, url: str, params: dict[str, Any]
    ) -> tuple[_Page, ApiCall]:
        retrying = Retrying(
            retry=retry_if_exception_type(TransientError),
            stop=stop_after_attempt(MAX_ATTEMPTS),
            wait=_wait,
            reraise=True,
        )
        for attempt in retrying:
            with attempt:
                number = attempt.retry_state.attempt_number
                call = ApiCall(
                    region=region, dataset=dataset, url=url, params=params, attempt=number
                )
                return self._send(call), call
        raise AssertionError("unreachable: Retrying returns or raises")

    def _send(self, call: ApiCall) -> _Page:
        where = f"{call.region} {call.dataset}"
        started = time.monotonic()
        # httpx errors include the full URL, key and all, so they are never re-raised or chained.
        response = None
        try:
            response = self._http.get(call.url, params={**call.params, "api_key": self._api_key})
            call.status_code = response.status_code
            call.response_body = response.text.replace(self._api_key, "[redacted]")
        except httpx.HTTPError as exc:
            call.exception = type(exc).__name__
        call.duration_ms = round((time.monotonic() - started) * 1000)
        self._on_call(call)

        if response is None:
            raise TransientError(f"{where}: {call.exception}", "connection", call)
        status = response.status_code
        if status in (401, 403):
            raise AuthError(f"{where}: HTTP {status}, EIA rejected the API key", "auth", call)
        if status == 429:
            error = TransientError(f"{where}: HTTP 429", "rate_limit", call)
            retry_after = response.headers.get("Retry-After", "")
            error.retry_after = int(retry_after) if retry_after.isdecimal() else None
            raise error
        if status >= 500:
            raise TransientError(f"{where}: HTTP {status}", "server_error", call)
        if not response.is_success:
            raise EiaError(f"{where}: HTTP {status}", "bad_request", call)
        try:
            return _Envelope.model_validate_json(call.response_body).response
        except ValidationError as exc:
            raise EiaError(
                f"{where}: unexpected response shape", "malformed_response", call
            ) from exc
