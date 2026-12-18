"""Fault injection: an httpx transport that breaks some requests on purpose.

Some kinds return false values, so chaos runs never write to grid_hourly.
"""

import logging
import random
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from grid_ingest.eia import DATASETS, REGIONS

Target = tuple[str, ...]  # EIA's respondent code, then its series codes
Row = dict[str, Any]

logger = logging.getLogger(__name__)

# Failures a run should get through. outage breaks one region and dataset for the whole run.
# revised_value only shows up if the same day was already loaded normally.
SURVIVABLE = [
    "timeout",
    "rate_limit",
    "server_error",
    "outage",
    "malformed",
    "bad_region",
    "truncated",
    "missing_hours",
    "duplicate_hour",
    "impossible_value",
    "outlier",
    "revised_value",
]
KINDS = [*SURVIVABLE, "expired_key"]


class ChaosTransport(httpx.BaseTransport):
    def __init__(
        self,
        kinds: Sequence[str],
        inner: httpx.BaseTransport | None = None,
        rng: random.Random | None = None,
    ):
        self._inner = inner or httpx.HTTPTransport()
        self._plan = _assign(kinds, rng or random.Random())
        self._seen: set[Target] = set()
        self._down: set[Target] = set()
        self.injected: list[str] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        target = tuple(value for key, value in params.multi_items() if key.startswith("facets"))
        if target in self._down:
            return httpx.Response(503, text="Service Unavailable")
        if target in self._seen:  # a retry or a later page
            return self._inner.handle_request(request)

        self._seen.add(target)
        kind = self._plan.get(target)
        if kind is None:
            return self._inner.handle_request(request)
        self.injected.append(kind)
        logger.warning("chaos: injecting %s into %s", kind, " ".join(target))
        return self._inject(kind, request, target)

    def _inject(self, kind: str, request: httpx.Request, target: tuple[str, ...]) -> httpx.Response:
        match kind:
            case "timeout":
                raise httpx.ReadTimeout("chaos: timeout", request=request)
            case "rate_limit":
                return httpx.Response(429, headers={"Retry-After": "1"}, text="Too Many Requests")
            case "server_error":
                return httpx.Response(500, text="Internal Server Error")
            case "outage":
                self._down.add(target)
                return httpx.Response(503, text="Service Unavailable")
            case "malformed":
                return httpx.Response(
                    200, json={"response": {"total": "72", "frequency": "hourly"}}
                )
            case "expired_key":
                return httpx.Response(403, json={"error": {"code": "API_KEY_INVALID"}})
            case "bad_region":
                # Sent to EIA for real, to get its real answer to a typo.
                url = request.url.copy_set_param("facets[respondent][]", "TYPO")
                headers = {"Host": request.url.host}
                return self._inner.handle_request(httpx.Request("GET", url, headers=headers))
            case "truncated":
                # The total still counts the lost rows, so paging should fetch them.
                return self._edit(request, lambda rows: rows[: len(rows) // 2], keep_total=True)
            case "missing_hours":
                return self._edit(request, _drop_three_hours)
            case "duplicate_hour":
                return self._edit(request, lambda rows: [*rows, rows[-1]])
            case "impossible_value":
                return self._edit(request, lambda rows: _change_last(rows, lambda value: -1))
            case "outlier":
                return self._edit(request, lambda rows: _change_last(rows, lambda value: value * 3))
            case "revised_value":
                return self._edit(request, lambda rows: _change_last(rows, lambda value: value + 1))
        raise ValueError(f"unknown chaos kind: {kind}")

    def _edit(
        self,
        request: httpx.Request,
        change: Callable[[list[Row]], list[Row]],
        keep_total: bool = False,
    ) -> httpx.Response:
        """Get the real response and change its rows."""
        response = self._inner.handle_request(request)
        response.read()
        if not response.is_success:
            return response
        body = response.json()
        page = body["response"]
        if page["data"]:
            page["data"] = change(page["data"])
        if not keep_total:
            page["total"] = str(len(page["data"]))
        return httpx.Response(200, json=body)

    def close(self) -> None:
        self._inner.close()


def _assign(kinds: Sequence[str], rng: random.Random) -> dict[Target, str]:
    """Pick a different region and dataset for each kind of failure."""
    free = [(code, *dataset.series) for code in REGIONS.values() for dataset in DATASETS.values()]
    rng.shuffle(free)
    plan: dict[Target, str] = {}
    # These two only count as errors in certain series, so they choose first.
    if "outlier" in kinds:
        target = next(t for t in free if t[1:] == ("D",))
        plan[target] = "outlier"
        free.remove(target)
        free.remove((target[0], "DF"))  # left alone: the check needs a good forecast
    if "impossible_value" in kinds:
        target = next(t for t in free if t[1:] in {("D",), ("DF",)})
        plan[target] = "impossible_value"
        free.remove(target)
    others = [kind for kind in dict.fromkeys(kinds) if kind not in plan.values()]
    return plan | dict(zip(free, others, strict=False))


def _drop_three_hours(rows: list[Row]) -> list[Row]:
    hours = sorted({row["period"] for row in rows})
    middle = len(hours) // 2
    lost = hours[middle : middle + 3]
    return [row for row in rows if row["period"] not in lost]


def _change_last(rows: list[Row], change: Callable[[float], float]) -> list[Row]:
    *rest, last = rows
    return [*rest, {**last, "value": str(change(float(last["value"])))}]
