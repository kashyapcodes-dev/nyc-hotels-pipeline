"""Airport access, pure (spec 16): config and value models shared by `routing/`, the pipeline
step and the site. No I/O. Airport times are derived values (never claims): see
`pipeline/airports.py`.
"""

from __future__ import annotations

import ipaddress
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from pydantic import Field, field_validator

from nychotels.domain.base import StrictFrozenModel
from nychotels.domain.models import AccessMode, Airport

EWR_TRANSIT_TEXT = "Rail: NJ Transit via AirTrain Newark"  # constant of `method_version`


def is_loopback_url(url: str) -> bool:
    host = urlparse(url).hostname or ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Destination(StrictFrozenModel):
    """Where the airport leg starts: one reference point per airport."""

    name: str
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    source: str  # where the coordinates come from; reviewed by a human


class FeedSpec(StrictFrozenModel):
    """A GTFS feed the graph build downloads (or, with `path`, a committed one)."""

    name: str
    url: str | None = None
    path: str | None = None  # repo-relative directory of a hand-authored feed


class OsmSpec(StrictFrozenModel):
    extracts: list[str]  # Geofabrik URLs, merged
    bbox: tuple[float, float, float, float]  # west, south, east, north: clip box


class OtpOptions(StrictFrozenModel):
    itineraries: int = Field(default=5, ge=1)
    max_walk_distance_m: int | None = Field(default=None, gt=0)  # None: engine default


class RoutingConfig(StrictFrozenModel):
    """`config/routing.yaml`."""

    feeds: list[FeedSpec]
    osm: OsmSpec
    destinations: dict[Airport, Destination]
    otp: OtpOptions = OtpOptions()
    departure_time: str = "10:00"
    timezone: str = "America/New_York"
    otp_image: str
    osrm_image: str

    @field_validator("destinations")
    @classmethod
    def _all_airports(cls, v: dict[Airport, Destination]) -> dict[Airport, Destination]:
        if set(v) != set(Airport):
            raise ValueError("destinations need exactly jfk, lga, ewr")
        return v


class AccessRow(StrictFrozenModel):
    """One stored (hotel, airport, mode) result, as computed or as read back."""

    airport: Airport
    mode: AccessMode
    minutes: int | None
    transfers: int | None
    route_summary: str | None
    geo_lat: float
    geo_lng: float
    computed_at: datetime
    method_version: str
    feed_versions: dict[str, Any]
    reference_departure: datetime
