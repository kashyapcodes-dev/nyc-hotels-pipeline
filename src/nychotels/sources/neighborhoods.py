"""Neighborhood lookup from vendored NYC 2020 Neighborhood Tabulation Areas (Manhattan).

A configured neighborhood (`config/neighborhoods.yaml`) is a set of NTAs. `neighborhood_for`
finds the NTA containing a point and the configured neighborhood it belongs to, if any.
`seed_neighborhoods` writes the configured neighborhoods to `core.neighborhoods`.
`register_dataset` records the NTA file as a snapshot so `neighborhood_id` claims can cite it.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache

from pydantic import BaseModel, ConfigDict
from shapely import Point, prepare
from shapely.geometry import shape
from shapely.geometry.base import BaseGeometry
from sqlalchemy import Connection

from nychotels.paths import PACKAGE_ROOT
from nychotels.settings import NeighborhoodConfig, load_neighborhoods
from nychotels.sources.snapshots import Snapshot, SnapshotStore
from nychotels.store.catalog_repo import NeighborhoodRepo

NTA_FILE = PACKAGE_ROOT / "data" / "reference" / "nta" / "nta2020_manhattan.geojson"
NTA_URL = "https://data.cityofnewyork.us/resource/9nt8-h7nd.geojson#boroname=Manhattan"
# Manhattan NTAs deliberately in no group (parks / islands without hotels; spec 11).
EXCLUDED_NTAS = frozenset({"Randall's Island", "Highbridge Park", "Inwood Hill Park"})


class NeighborhoodMatch(BaseModel):
    model_config = ConfigDict(frozen=True)

    nta_code: str  # e.g. MN0502
    nta_name: str  # e.g. Midtown-Times Square
    slug: str | None  # configured neighborhood, None if this NTA is not in one


@dataclass(frozen=True)
class _Nta:
    code: str
    name: str
    geometry: BaseGeometry


@cache
def _ntas() -> tuple[_Nta, ...]:
    data = json.loads(NTA_FILE.read_text(encoding="utf-8"))
    out: list[_Nta] = []
    for f in data["features"]:
        geom = shape(f["geometry"])
        prepare(geom)
        out.append(_Nta(f["properties"]["nta2020"], f["properties"]["ntaname"], geom))
    return tuple(out)


def nta_names() -> set[str]:
    return {n.name for n in _ntas()}


def neighborhood_for(
    lat: float, lng: float, configs: Sequence[NeighborhoodConfig] | None = None
) -> NeighborhoodMatch | None:
    """The NTA containing the point (boundary counts as inside); None outside every NTA."""
    configs = load_neighborhoods() if configs is None else configs
    point = Point(lng, lat)
    for nta in _ntas():
        if nta.geometry.covers(point):
            slug = next((c.slug for c in configs if nta.name in c.nta_names), None)
            return NeighborhoodMatch(nta_code=nta.code, nta_name=nta.name, slug=slug)
    return None


def seed_neighborhoods(
    conn: Connection, configs: Sequence[NeighborhoodConfig] | None = None
) -> dict[str, int]:
    """Upsert configured neighborhoods; returns slug -> id. Rejects unknown NTA names."""
    configs = load_neighborhoods() if configs is None else configs
    known = nta_names()
    unknown = sorted({n for c in configs for n in c.nta_names} - known)
    if unknown:
        raise ValueError(f"neighborhoods.yaml names NTAs not in {NTA_FILE.name}: {unknown}")
    repo = NeighborhoodRepo(conn)
    return {c.slug: repo.upsert(c.slug, c.name, c.active) for c in configs}


def register_dataset(store: SnapshotStore) -> Snapshot:
    """Record the vendored NTA file as a snapshot (idempotent)."""
    return store.put_file(NTA_URL, NTA_FILE, "json")
