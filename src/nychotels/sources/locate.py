"""`hotels sources locate`: one address through both geocoders, then what the repo knows about it.

Results are returned, not printed: the CLI renders them.
"""

from __future__ import annotations

from nychotels.domain.base import FrozenModel
from nychotels.sources.geocode import (
    Geocode,
    GeocodeMiss,
    GeoSearch,
    Nominatim,
    distance_m,
)
from nychotels.sources.neighborhoods import NeighborhoodMatch, neighborhood_for
from nychotels.sources.ports import FetchPort
from nychotels.sources.subway import Dataset, NearestStation, nearest_station


class Located(FrozenModel):
    """Per provider in order (GeoSearch, Nominatim); the first hit anchors the stations."""

    results: list[Geocode | GeocodeMiss]


async def geocode_both(fetcher: FetchPort, address: str) -> Located:
    return Located(
        results=[
            await GeoSearch(fetcher).geocode(address),
            await Nominatim(fetcher).geocode(address),
        ]
    )


def hits(located: Located) -> list[Geocode]:
    return [r for r in located.results if isinstance(r, Geocode)]


def apart_m(located: Located) -> float | None:
    """Between the two geocoders, when both found the address."""
    found = hits(located)
    return distance_m(found[0], found[1]) if len(found) == 2 else None


def neighborhood_of(g: Geocode) -> NeighborhoodMatch | None:
    return neighborhood_for(g.geo.lat, g.geo.lng)


def stations_near(g: Geocode) -> list[tuple[Dataset, NearestStation]]:
    return [(ds, nearest_station(g.geo.lat, g.geo.lng, ds)) for ds in Dataset]
