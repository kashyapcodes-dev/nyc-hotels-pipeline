"""Builders for spec 15 tests: fictional DOHMH / Overpass / Wikidata / NYS bodies around one
point, parsed with the real parsers, and registered as snapshots under the real URLs."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from nychotels.domain.models import Geo
from nychotels.domain.places import PlacesConfig, PlacesData
from nychotels.settings import load_places
from nychotels.sources.places import (
    DOHMH_COLUMNS,
    NYS_COLUMNS,
    PlacesSnapshots,
    dohmh_url,
    nys_url,
    overpass_url,
    parse_dohmh,
    parse_nys,
    parse_overpass,
    parse_wikidata,
    wikidata_url,
)
from nychotels.sources.snapshots import SnapshotStore

HOTEL = Geo(lat=40.75934, lng=-73.98612)  # tests/refresh_fakes.GEO
AS_OF = date(2026, 12, 2)
M_PER_DEG = 111_195.0


def at(north_m: float, east_m: float = 0.0, origin: Geo = HOTEL) -> Geo:
    """A point this many metres north and east of `origin` (small distances only)."""
    import math

    return Geo(
        lat=origin.lat + north_m / M_PER_DEG,
        lng=origin.lng + east_m / (M_PER_DEG * math.cos(math.radians(origin.lat))),
    )


def cfg() -> PlacesConfig:
    return load_places()


@dataclass(frozen=True)
class R:
    """A DOHMH place: its inspections, newest last (each `(date, grade, grade date)`)."""

    camis: str
    name: str
    cuisine: str
    geo: Geo | None
    inspections: tuple[tuple[date, str, date | None], ...] = ((date(2026, 6, 1), "A", None),)


@dataclass(frozen=True)
class Osm:
    """An OSM element."""

    id: int
    name: str | None
    geo: Geo
    tags: dict[str, str] = field(default_factory=dict[str, str])
    type: str = "node"


@dataclass(frozen=True)
class W:
    qid: str
    label: str | None
    geo: Geo | None


@dataclass(frozen=True)
class S:
    license: str
    name: str
    geo: Geo | None


def _q(*cells: str) -> str:
    return ",".join(f'"{c}"' for c in cells)


def _stamp(d: date | None) -> str:
    return "" if d is None else f"{d.isoformat()}T00:00:00.000"


def dohmh_csv(rows: list[R]) -> str:
    lines = [DOHMH_COLUMNS]
    for r in rows:
        for inspected, grade, graded in r.inspections:
            lat = "" if r.geo is None else f"{r.geo.lat:.6f}"
            lng = "" if r.geo is None else f"{r.geo.lng:.6f}"
            lines.append(
                _q(
                    r.camis, r.name, "Manhattan", "1", "WEST 45 STREET", "10036", r.cuisine,
                    _stamp(inspected), grade, _stamp(graded or (inspected if grade else None)),
                    lat, lng,
                )
            )  # fmt: skip
    return "\n".join(lines) + "\n"


def overpass_json(els: list[Osm]) -> str:
    out: list[str] = []
    for e in els:
        tags = dict(e.tags)
        if e.name is not None:
            tags["name"] = e.name
        body: dict[str, object] = {"type": e.type, "id": e.id}
        if e.type == "node":
            body |= {"lat": round(e.geo.lat, 6), "lon": round(e.geo.lng, 6)}
        else:
            body["center"] = {"lat": round(e.geo.lat, 6), "lon": round(e.geo.lng, 6)}
        if tags:
            body["tags"] = tags
        out.append(json.dumps(body, separators=(",", ":")))
    return '{"version":0.6,"elements":[\n' + ",\n".join(out) + "\n]}\n"


def wikidata_json(w: W) -> str:
    entity: dict[str, object] = {"id": w.qid}
    if w.label is not None:
        entity["labels"] = {"en": {"language": "en", "value": w.label}}
    if w.geo is not None:
        entity["claims"] = {
            "P625": [
                {
                    "mainsnak": {
                        "datavalue": {
                            "value": {
                                "latitude": round(w.geo.lat, 6),
                                "longitude": round(w.geo.lng, 6),
                            }
                        }
                    }
                }
            ]
        }
    return json.dumps({"entities": {w.qid: entity}}, separators=(",", ":")) + "\n"


def nys_csv(rows: list[S]) -> str:
    lines = [NYS_COLUMNS]
    for s in rows:
        point = "" if s.geo is None else f"POINT ({s.geo.lng:.6f} {s.geo.lat:.6f})"
        lines.append(_q("NEW YORK", s.license, s.name, "1", "WEST 44 STREET", "10036", point))
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class World:
    dohmh: list[R] = field(default_factory=list[R])
    food: list[Osm] = field(default_factory=list[Osm])
    attractions: list[Osm] = field(default_factory=list[Osm])
    grocery: list[Osm] = field(default_factory=list[Osm])
    wikidata: list[W] = field(default_factory=list[W])
    nys: list[S] = field(default_factory=list[S])

    def parse(self) -> PlacesData:
        """What the real parsers make of the generated bodies (snapshot ids 1 to 6)."""
        return PlacesData(
            dohmh=parse_dohmh(dohmh_csv(self.dohmh), 1),
            nys=parse_nys(nys_csv(self.nys), 2),
            osm_food=parse_overpass(overpass_json(self.food), 3),
            osm_attractions=parse_overpass(overpass_json(self.attractions), 4),
            osm_grocery=parse_overpass(overpass_json(self.grocery), 5),
            wikidata={w.qid: parse_wikidata(wikidata_json(w), 6, w.qid) for w in self.wikidata},
        )

    def register(
        self, store: SnapshotStore, *, as_of: date = AS_OF, config: PlacesConfig | None = None
    ) -> PlacesSnapshots:
        """Store the bodies under the URLs `refresh_places` uses; returns the located set."""
        c = config or cfg()
        put = lambda url, body, kind: store.put(url, body, kind, robots_allowed=None).id  # noqa: E731
        dohmh = put(dohmh_url(as_of, 0), dohmh_csv(self.dohmh), "text")
        nys = put(nys_url(0), nys_csv(self.nys), "text")
        osm = {
            "food": put(overpass_url(c, "food"), overpass_json(self.food), "json"),
            "attractions": put(
                overpass_url(c, "attractions"), overpass_json(self.attractions), "json"
            ),
            "grocery": put(overpass_url(c, "grocery"), overpass_json(self.grocery), "json"),
        }
        for w in self.wikidata:
            put(wikidata_url(w.qid), wikidata_json(w), "json")
        return PlacesSnapshots(
            dohmh=[dohmh], nys=[nys], osm=osm, oldest=datetime.now().astimezone() - timedelta(0)
        )
