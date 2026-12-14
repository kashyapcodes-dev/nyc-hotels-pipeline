"""Geocoders: NYC Planning GeoSearch (primary, tier 1) and OSM Nominatim (cross-check,
tier 2). Two different domains, so one can verify the other (architecture §5, §10).

Every request goes through the fetcher, so each response is a snapshot (the provenance of
a `geo` claim), cached by URL and rate limited (`apis` in `config/sources.yaml`).
Results are parsed from the stored snapshot body. Distances use `domain.geo.haversine_m`.

`reverse_url` / `parse_reverse` / `reverse_geocode`: GeoSearch reverse lookup, used only by
the bulk import (spec 11) to turn a point into an address hint for the explorer.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Literal, Protocol
from urllib.parse import urlencode

from pydantic import ValidationError

from nychotels.domain.base import FrozenModel
from nychotels.domain.geo import haversine_m
from nychotels.domain.models import Geo
from nychotels.sources.ports import FetchPort, SnapshotReader
from nychotels.sources.snapshots import Snapshot

GEOSEARCH_URL = "https://geosearch.planninglabs.nyc/v2/search"
GEOSEARCH_REVERSE_URL = "https://geosearch.planninglabs.nyc/v2/reverse"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"

type Provider = Literal["geosearch", "nominatim"]


class Geocode(FrozenModel):
    provider: Provider
    geo: Geo
    label: str
    postal_code: str | None
    snapshot_id: int
    cached: bool


class GeocodeMiss(FrozenModel):
    provider: Provider
    reason: str  # fetch refusal/failure reason, or "no_match" / "bad_response"
    snapshot_id: int | None = None


class Geocoder(Protocol):
    provider: Provider

    async def geocode(
        self, address: str, *, run_id: uuid.UUID | None = None
    ) -> Geocode | GeocodeMiss: ...


class _FetchingGeocoder:
    provider: Provider

    def __init__(self, fetcher: FetchPort, snapshots: SnapshotReader | None = None) -> None:
        self.fetcher = fetcher
        self.snapshots: SnapshotReader = snapshots or fetcher.store

    def url_for(self, address: str) -> str:
        raise NotImplementedError

    def parse(self, data: Any) -> tuple[Geo, str, str | None] | None:
        raise NotImplementedError

    async def geocode(
        self, address: str, *, run_id: uuid.UUID | None = None
    ) -> Geocode | GeocodeMiss:
        got = await self.fetcher.fetch(self.url_for(address), run_id=run_id)
        if not isinstance(got, Snapshot):
            return GeocodeMiss(provider=self.provider, reason=got.reason)
        try:
            parsed = self.parse(json.loads(self.snapshots.raw(got.id)))
        except (ValueError, KeyError, IndexError, TypeError, ValidationError):
            return GeocodeMiss(provider=self.provider, reason="bad_response", snapshot_id=got.id)
        if parsed is None:
            return GeocodeMiss(provider=self.provider, reason="no_match", snapshot_id=got.id)
        geo, label, postal = parsed
        return Geocode(
            provider=self.provider,
            geo=geo,
            label=label,
            postal_code=postal,
            snapshot_id=got.id,
            cached=got.cached,
        )


class GeoSearch(_FetchingGeocoder):
    """NYC Planning GeoSearch v2 (Pelias, GeoJSON). Geocoder of record for NYC."""

    provider: Provider = "geosearch"

    def url_for(self, address: str) -> str:
        return f"{GEOSEARCH_URL}?{urlencode({'text': address, 'size': 1})}"

    def parse(self, data: Any) -> tuple[Geo, str, str | None] | None:
        features = data["features"]
        if not features:
            return None
        lng, lat = features[0]["geometry"]["coordinates"][:2]
        props = features[0]["properties"]
        return Geo(lat=lat, lng=lng), str(props.get("label", "")), props.get("postalcode")


REVERSE_RADIUS_KM = 0.1  # Pelias `boundary.circle.radius` is in km: a hit is within 100 m


class ReverseHit(FrozenModel):
    """Nearest GeoSearch address/venue to a point (bulk import, spec 11). Explorer hint only."""

    label: str
    geo: Geo
    postal_code: str | None


def reverse_url(lat: float, lng: float) -> str:
    """GeoSearch `/v2/reverse` for a point (6 decimals, ~0.1 m, so the URL caches stably)."""
    query = {
        "point.lat": f"{lat:.6f}",
        "point.lon": f"{lng:.6f}",
        "boundary.circle.radius": REVERSE_RADIUS_KM,
        "size": 1,
    }
    return f"{GEOSEARCH_REVERSE_URL}?{urlencode(query)}"


def parse_reverse(data: Any) -> ReverseHit | None:
    """The first feature if it lies within the radius. Pelias falls back to a coarse
    (region/locality) feature far away when nothing is near and ignores the radius then,
    so its `distance` (km) is checked here. Malformed bodies raise (KeyError, TypeError, ...)."""
    features = data["features"]
    if not features:
        return None
    props = features[0]["properties"]
    distance = props.get("distance")
    label = str(props.get("label") or "").strip()
    if distance is None or float(distance) > REVERSE_RADIUS_KM or not label:
        return None
    lng, lat = features[0]["geometry"]["coordinates"][:2]
    return ReverseHit(label=label, geo=Geo(lat=lat, lng=lng), postal_code=props.get("postalcode"))


async def reverse_geocode(
    fetcher: FetchPort, lat: float, lng: float, snapshots: SnapshotReader | None = None
) -> ReverseHit | None:
    """Fetch (snapshotted, cached, rate limited) and parse; None on any miss or failure."""
    got = await fetcher.fetch(reverse_url(lat, lng))
    if not isinstance(got, Snapshot):
        return None
    try:
        return parse_reverse(json.loads((snapshots or fetcher.store).raw(got.id)))
    except (ValueError, KeyError, IndexError, TypeError, ValidationError):
        return None


class Nominatim(_FetchingGeocoder):
    """OSM Nominatim (jsonv2). Usage policy: <= 1 request/s, identifying User-Agent,
    results cached (the snapshot cache), attribution: data (c) OpenStreetMap contributors, ODbL."""

    provider: Provider = "nominatim"

    def url_for(self, address: str) -> str:
        query = {"q": address, "format": "jsonv2", "limit": 1, "countrycodes": "us"}
        return f"{NOMINATIM_URL}?{urlencode(query)}"

    def parse(self, data: Any) -> tuple[Geo, str, str | None] | None:
        if not data:
            return None
        hit = data[0]
        if hit.get("category") == "highway":
            # No building match in OSM: Nominatim returns an arbitrary point on the street,
            # which cannot confirm (or contradict) a building's location.
            return None
        return Geo(lat=float(hit["lat"]), lng=float(hit["lon"])), str(hit["display_name"]), None


def distance_m(a: Geocode, b: Geocode) -> float:
    return haversine_m(a.geo, b.geo)
