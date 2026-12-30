"""Nearest subway station from two vendored MTA datasets (architecture §10).

- `mta_stations`: MTA Subway Stations (data.ny.gov), one row per station with "Daytime Routes".
- `mta_gtfs`: MTA GTFS static (mta.info), reduced by `data/reference/vendor.py` to one row
  per parent station with the lines that stop there on weekday daytime trips.

Both are MTA-published, so agreement is a consistency check, not independent confirmation.
Stations in one complex (e.g. Times Sq-42 St and 42 St-Port Authority) are merged: by
"Complex ID" in the stations dataset, by GTFS `transfers.txt` between different stops in
the other. A complex's name is its stop names, sorted and joined with " / ".

`register_datasets` records each file as a snapshot under its publisher's URL, so system
claims can cite it. Distances use `domain.geo.haversine_m`; the walk-time formula is
`domain.places.walk_minutes` (one formula, spec 15).
"""

from __future__ import annotations

import csv
from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import NamedTuple

from pydantic import BaseModel, ConfigDict

from nychotels.domain.geo import haversine_m
from nychotels.domain.models import Geo
from nychotels.domain.places import walk_minutes
from nychotels.paths import REFERENCE_DIR
from nychotels.sources.snapshots import Snapshot, SnapshotStore


class Dataset(StrEnum):
    STATIONS = "mta_stations"
    GTFS = "mta_gtfs"


@dataclass(frozen=True)
class DatasetFile:
    url: str  # where the publisher serves it; a fragment marks our derived reduction
    path: Path


DATASETS: dict[Dataset, DatasetFile] = {
    Dataset.STATIONS: DatasetFile(
        "https://data.ny.gov/resource/39hk-dx4f.csv",
        REFERENCE_DIR / "mta_stations" / "stations.csv",
    ),
    Dataset.GTFS: DatasetFile(
        "http://web.mta.info/developers/data/nyct/subway/google_transit.zip#stop_routes.csv",
        REFERENCE_DIR / "mta_gtfs" / "stop_routes.csv",
    ),
}
GTFS_TRANSFERS = REFERENCE_DIR / "mta_gtfs" / "transfers.txt"


class NearestStation(BaseModel):
    model_config = ConfigDict(frozen=True)

    dataset: Dataset
    complex_id: str
    name: str
    lines: tuple[str, ...]
    geo: Geo  # the complex member closest to the query point
    distance_m: float
    walk_minutes: int  # estimated


@dataclass(frozen=True)
class _Stop:
    name: str
    geo: Geo
    lines: frozenset[str]


@dataclass(frozen=True)
class _Complex:
    id: str
    stops: tuple[_Stop, ...]

    @property
    def name(self) -> str:
        return " / ".join(sorted({s.name for s in self.stops}))

    @property
    def lines(self) -> tuple[str, ...]:
        return tuple(sorted(set().union(*(s.lines for s in self.stops))))


class Candidate(NamedTuple):
    """A station to record, and the GTFS complex next to it that cross-checks its facts.
    Both distances and walk times are from the query point."""

    station: NearestStation
    check: NearestStation


def nearest_station(lat: float, lng: float, dataset: Dataset) -> NearestStation:
    """The dataset's complex closest to the point."""
    return _ranked(Geo(lat=lat, lng=lng), dataset)[0]


def station_candidates(point: Geo, count: int) -> list[Candidate]:
    """The `count` closest complexes of the stations dataset, ordered by (distance,
    complex_id), each paired with the GTFS complex nearest its coordinates."""
    gtfs = {s.complex_id: s for s in _ranked(point, Dataset.GTFS)}
    return [
        Candidate(s, gtfs[nearest_station(s.geo.lat, s.geo.lng, Dataset.GTFS).complex_id])
        for s in _ranked(point, Dataset.STATIONS)[:count]
    ]


def _ranked(point: Geo, dataset: Dataset) -> list[NearestStation]:
    """Every complex, measured to its member stop closest to `point`, nearest first."""
    found: list[NearestStation] = []
    for cx in _complexes(dataset):
        stop = min(cx.stops, key=lambda s: haversine_m(point, s.geo))
        d = haversine_m(point, stop.geo)
        found.append(
            NearestStation(
                dataset=dataset,
                complex_id=cx.id,
                name=cx.name,
                lines=cx.lines,
                geo=stop.geo,
                distance_m=round(d, 1),
                walk_minutes=walk_minutes(d),
            )
        )
    assert found, f"{dataset} has no stations"
    return sorted(found, key=lambda s: (s.distance_m, s.complex_id))


def register_datasets(store: SnapshotStore) -> dict[Dataset, Snapshot]:
    """Record both vendored files as snapshots (idempotent)."""
    return {ds: store.put_file(f.url, f.path, "text") for ds, f in DATASETS.items()}


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #
@cache
def _complexes(dataset: Dataset) -> tuple[_Complex, ...]:
    groups: dict[str, list[_Stop]] = defaultdict(list)
    match dataset:
        case Dataset.STATIONS:
            for row in _rows(DATASETS[dataset].path):
                stop = _Stop(
                    row["Stop Name"],
                    Geo(lat=float(row["GTFS Latitude"]), lng=float(row["GTFS Longitude"])),
                    frozenset(row["Daytime Routes"].split()),
                )
                groups[row["Complex ID"]].append(stop)
        case Dataset.GTFS:
            rows = _rows(DATASETS[dataset].path)
            root = _transfer_groups([r["stop_id"] for r in rows], _rows(GTFS_TRANSFERS))
            for row in rows:
                stop = _Stop(
                    row["stop_name"],
                    Geo(lat=float(row["stop_lat"]), lng=float(row["stop_lon"])),
                    frozenset(row["routes"].split()),
                )
                groups[root[row["stop_id"]]].append(stop)
    return tuple(_Complex(cid, tuple(stops)) for cid, stops in sorted(groups.items()))


def _rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _transfer_groups(stop_ids: list[str], transfers: list[dict[str, str]]) -> dict[str, str]:
    """Union-find over transfers between different stops; each stop -> smallest id in group."""
    parent = {s: s for s in stop_ids}

    def find(s: str) -> str:
        while parent[s] != s:
            parent[s] = parent[parent[s]]
            s = parent[s]
        return s

    for t in transfers:
        a, b = t["from_stop_id"], t["to_stop_id"]
        if a != b and a in parent and b in parent:
            ra, rb = find(a), find(b)
            parent[max(ra, rb)] = min(ra, rb)
    return {s: find(s) for s in stop_ids}
