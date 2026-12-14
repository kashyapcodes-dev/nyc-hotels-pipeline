"""OpenTripPlanner 2 client (spec 16). API used: the GTFS GraphQL `plan` query at
`POST /otp/gtfs/v1` (pinned image 2.10.0). Local engine only, so plain `httpx`."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx

from nychotels.routing.models import EngineDown, RoutingError, TransitResult
from nychotels.routing.summary import parse_otp_plan

API = "graphql"  # the API this client speaks (recorded in feed_versions by the build)
QUERY = """
query Plan($from: InputCoordinates!, $to: InputCoordinates!, $date: String!, $time: String!,
           $n: Int!, $walk: Float) {
  plan(from: $from, to: $to, date: $date, time: $time, arriveBy: false, numItineraries: $n,
       transportModes: [{mode: TRANSIT}, {mode: WALK}], maxWalkDistance: $walk) {
    itineraries {
      duration
      legs { mode route { shortName longName agency { name } } }
    }
  }
}
"""


class OtpClient:
    def __init__(
        self,
        base_url: str,
        *,
        itineraries: int = 5,
        max_walk_m: int | None = None,
        timeout_s: float = 30.0,
        client: httpx.Client | None = None,
    ) -> None:
        self.base = base_url.rstrip("/")
        self.itineraries = itineraries
        self.max_walk_m = max_walk_m
        self.http = client or httpx.Client(timeout=timeout_s)

    def ping(self) -> None:
        try:
            self.http.get(f"{self.base}/otp/").raise_for_status()
        except httpx.HTTPError as e:
            raise EngineDown("otp") from e

    def plan(
        self, origin: tuple[float, float], dest: tuple[float, float], depart: datetime
    ) -> TransitResult | None:
        variables: dict[str, Any] = {
            "from": {"lat": origin[0], "lon": origin[1]},
            "to": {"lat": dest[0], "lon": dest[1]},
            "date": depart.strftime("%Y-%m-%d"),
            "time": depart.strftime("%H:%M"),
            "n": self.itineraries,
            "walk": float(self.max_walk_m) if self.max_walk_m else None,
        }
        try:
            resp = self.http.post(
                f"{self.base}/otp/gtfs/v1", json={"query": QUERY, "variables": variables}
            )
            resp.raise_for_status()
            body: dict[str, Any] = resp.json()
        except (httpx.HTTPError, ValueError) as e:
            raise RoutingError(f"otp request failed: {type(e).__name__}") from e
        return parse_otp_plan(body)
