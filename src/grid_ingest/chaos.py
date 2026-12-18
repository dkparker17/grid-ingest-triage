"""Fault injection: an httpx transport that breaks some requests on purpose.

It only breaks requests or drops rows. It never invents values, so a chaos run cannot put
false data in grid_hourly.
"""

import json
import logging
import random
from collections.abc import Sequence

import httpx

from grid_ingest.eia import DATASETS, REGIONS

logger = logging.getLogger(__name__)

# Failures a run should get through. outage breaks one region and dataset for the whole run.
SURVIVABLE = [
    "timeout",
    "rate_limit",
    "server_error",
    "outage",
    "malformed",
    "bad_region",
    "truncated",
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
        # A run makes at least one request per region and dataset, so each kind gets its turn.
        slots = (rng or random.Random()).sample(range(len(REGIONS) * len(DATASETS)), len(kinds))
        self._plan = dict(zip(slots, kinds, strict=True))
        self._targets: list[tuple[str, ...]] = []
        self._down: set[tuple[str, ...]] = set()
        self.injected: list[str] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        target = tuple(value for key, value in params.multi_items() if key.startswith("facets"))
        if target in self._down:
            return httpx.Response(503, text="chaos: outage")
        if target in self._targets:  # a retry or a later page
            return self._inner.handle_request(request)

        kind = self._plan.get(len(self._targets))
        self._targets.append(target)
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
                return httpx.Response(429, headers={"Retry-After": "1"}, text="chaos: slow down")
            case "server_error":
                return httpx.Response(500, text="chaos: server error")
            case "outage":
                self._down.add(target)
                return httpx.Response(503, text="chaos: outage")
            case "malformed":
                return httpx.Response(200, json={"response": {"warning": "chaos: no data key"}})
            case "expired_key":
                return httpx.Response(403, text="chaos: API_KEY_INVALID")
            case "bad_region":
                # Sent to EIA for real, to get its real answer to a typo.
                url = request.url.copy_set_param("facets[respondent][]", "TYPO")
                headers = {"Host": request.url.host}
                return self._inner.handle_request(httpx.Request("GET", url, headers=headers))
            case "truncated":
                response = self._inner.handle_request(request)
                response.read()
                body = response.json()
                rows = body["response"]["data"]
                body["response"]["data"] = rows[: len(rows) // 2]
                return httpx.Response(response.status_code, text=json.dumps(body))
        raise ValueError(f"unknown chaos kind: {kind}")

    def close(self) -> None:
        self._inner.close()
