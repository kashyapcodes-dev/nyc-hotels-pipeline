"""OSRM client (spec 16): `GET /route/v1/driving/...`, car profile, no alternatives. The
profile's duration is used as is (free flow). Local engine only, so plain `httpx`."""

from __future__ import annotations

from typing import Any

import httpx

from nychotels.routing.models import CarResult, EngineDown, RoutingError
from nychotels.routing.summary import parse_osrm_route

HEALTH_PATH = "-73.9857,40.7484;-73.9772,40.7527"  # two Midtown points


class OsrmClient:
    def __init__(
        self, base_url: str, *, timeout_s: float = 30.0, client: httpx.Client | None = None
    ) -> None:
        self.base = base_url.rstrip("/")
        self.http = client or httpx.Client(timeout=timeout_s)

    def _get(self, path: str) -> dict[str, Any]:
        resp = self.http.get(
            f"{self.base}/route/v1/driving/{path}",
            params={"alternatives": "false", "overview": "false", "steps": "false"},
        )
        if resp.status_code not in (200, 400):  # 400 carries `NoRoute`/`NoSegment` bodies
            resp.raise_for_status()
        body: dict[str, Any] = resp.json()
        return body

    def ping(self) -> None:
        try:
            self._get(HEALTH_PATH)
        except (httpx.HTTPError, ValueError) as e:
            raise EngineDown("osrm") from e

    def route(self, origin: tuple[float, float], dest: tuple[float, float]) -> CarResult | None:
        path = f"{origin[1]},{origin[0]};{dest[1]},{dest[0]}"
        try:
            body = self._get(path)
        except (httpx.HTTPError, ValueError) as e:
            raise RoutingError(f"osrm request failed: {type(e).__name__}") from e
        if body.get("code") == "NoSegment":
            return None  # a point too far from any road: no route
        return parse_osrm_route(body)
