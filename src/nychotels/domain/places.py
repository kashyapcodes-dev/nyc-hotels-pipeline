"""Local places, pure (spec 15): names, matching, eligibility, selection. No I/O, no clock,
no model. The download and parsers are `sources/places.py`; the pipeline role that turns a
selection into claims is `pipeline/places_step.py`.

Flow: parsed records (`PlacesData`) -> `build_index` (eligibility, one global name-and-distance
match per second source) -> `select` (per hotel: window, caps, order). A place is shown only when
two independent publishers agree it exists where we say; the rest are counted `single_source`.

Walk time is the one architecture section 10 formula, `ceil(haversine * 1.3 / 80)`, always
"estimated"; `WALK_*` live here and `sources/subway.py` imports them.
"""

from __future__ import annotations

import calendar
import math
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Literal, Self

from pydantic import Field, model_validator

from nychotels.domain.base import StrictFrozenModel
from nychotels.domain.geo import haversine_m
from nychotels.domain.models import Geo, PlaceKind
from nychotels.domain.text import normalize_text

# DOHMH columns we download, in order: the layout of the one-line CSV quote a claim cites
DOHMH_FIELDS = [
    "camis",
    "dba",
    "boro",
    "building",
    "street",
    "zipcode",
    "cuisine_description",
    "inspection_date",
    "grade",
    "grade_date",
    "latitude",
    "longitude",
]
WALK_DETOUR = 1.3  # street grid vs straight line
WALK_M_PER_MIN = 80.0
MAX_MATCH_RADIUS_M = 150.0  # the grid below covers neighbours within this
_CELL_DEG = 0.002  # grid cell: >= 168 m in longitude at NYC's latitude
_GENERIC_TOKENS = frozenset(
    [
        "the",
        "restaurant",
        "cafe",
        "coffee",
        "bar",
        "pub",
        "grill",
        "kitchen",
        "nyc",
        "ny",
        "inc",
        "llc",
    ]
)
_WIKIDATA_ID = re.compile(r"^Q[1-9][0-9]*$")
FOOD_KINDS = (PlaceKind.RESTAURANT, PlaceKind.CAFE, PlaceKind.BAR)
CATEGORY_ORDER = (
    PlaceKind.RESTAURANT,
    PlaceKind.CAFE,
    PlaceKind.BAR,
    PlaceKind.ATTRACTION,
    PlaceKind.GROCERY,
)


# --------------------------------------------------------------------------- #
# Config (config/places.yaml, loaded by settings.load_places)
# --------------------------------------------------------------------------- #
class CategoryConfig(StrictFrozenModel):
    """One place category. `source` says whose record is the claim source: `dohmh` for food
    (OSM is the cross-check, `osm` lists its `amenity` values), `osm` for the rest (`tags`
    selects features; `second_source` is the cross-check)."""

    max: int = Field(gt=0)
    source: Literal["dohmh", "osm"]
    osm: list[str] = []
    tags: dict[Literal["amenity", "tourism", "shop"], list[str]] = {}
    require_grade: Literal["A", "B", "C"] | None = None
    one_per_cuisine: bool = False
    require_wikidata: bool = False
    second_source: Literal["wikidata", "nys_retail_food"] | None = None
    wikidata_radius_m: float | None = Field(default=None, gt=0, le=MAX_MATCH_RADIUS_M)
    match_radius_m: float | None = Field(default=None, gt=0, le=MAX_MATCH_RADIUS_M)

    @model_validator(mode="after")
    def _coherent(self) -> Self:
        if self.source == "dohmh" and not self.osm:
            raise ValueError("a dohmh category needs its osm amenity values")
        if self.source == "osm" and (not self.tags or self.second_source is None):
            raise ValueError("an osm category needs tags and a second_source")
        if self.second_source == "wikidata" and self.wikidata_radius_m is None:
            raise ValueError("second_source wikidata needs wikidata_radius_m")
        return self

    def osm_tags(self) -> dict[str, list[str]]:
        """The OSM key -> values this category selects (food: `amenity`)."""
        return {k: list(v) for k, v in self.tags.items()} or {"amenity": list(self.osm)}


class PlacesConfig(StrictFrozenModel):
    """`config/places.yaml`."""

    window_minutes: int = Field(gt=0)
    match_radius_m: float = Field(gt=0, le=MAX_MATCH_RADIUS_M)
    operating_months: int = Field(gt=0)
    categories: dict[Literal["restaurant", "cafe", "bar", "attraction", "grocery"], CategoryConfig]
    cafe_cuisines: list[str]
    closed_keys: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _all_categories(self) -> Self:
        if len(self.categories) != len(CATEGORY_ORDER):
            raise ValueError("categories: restaurant, cafe, bar, attraction and grocery")
        return self

    def category(self, kind: PlaceKind) -> CategoryConfig:
        return self.categories[kind.value]  # type: ignore[index]

    def food_amenities(self) -> list[str]:
        """Every OSM `amenity` value a food category lists (the food Overpass request)."""
        return sorted({a for k in FOOD_KINDS for a in self.category(k).osm})


# --------------------------------------------------------------------------- #
# Walk window
# --------------------------------------------------------------------------- #
def walk_minutes(distance_m: float) -> int:
    """Estimated walk: ceil(haversine * 1.3 / 80 m per minute)."""
    return math.ceil(distance_m * WALK_DETOUR / WALK_M_PER_MIN)


def window_m(minutes: int) -> float:
    """Straight-line distance of an N-minute estimated walk (10 min = 615.38 m)."""
    return minutes * WALK_M_PER_MIN / WALK_DETOUR


# --------------------------------------------------------------------------- #
# Names
# --------------------------------------------------------------------------- #
def _tokens(name: str) -> list[str]:
    """Normalized tokens with the bigram 'new york' removed."""
    words = normalize_text(name).split()
    out: list[str] = []
    i = 0
    while i < len(words):
        if words[i : i + 2] == ["new", "york"]:
            i += 2
            continue
        out.append(words[i])
        i += 1
    return out


def normalize_place_name(name: str) -> str:
    """Comparison form of a place name: `normalize_text` ('&' = 'and', no punctuation or
    apostrophes), then the generic words (the, restaurant, cafe, coffee, bar, pub, grill, kitchen,
    nyc, ny, 'new york', inc, llc) dropped, but only while another word remains."""
    words = _tokens(name)
    kept = [w for w in words if w not in _GENERIC_TOKENS]
    return " ".join(kept or normalize_text(name).split())


def place_named(name: str, text: str) -> bool:
    """`text` names this place: its normalized name, or its comparison form (generic words
    removed from both sides), appears on word boundaries."""
    plain = normalize_text(name)
    flat = normalize_text(text)
    if plain and f" {plain} " in f" {flat} ":
        return True
    key = normalize_place_name(name)
    stripped = " ".join(w for w in _tokens(text) if w not in _GENERIC_TOKENS)
    return bool(key) and f" {key} " in f" {stripped} "


def valid_wikidata(tag: str | None) -> bool:
    """An OSM `wikidata` tag is an item id: Q followed by a positive integer."""
    return tag is not None and _WIKIDATA_ID.match(tag) is not None


def osm_closed(tags: Mapping[str, str], closed_keys: Iterable[str]) -> bool:
    """A lifecycle key (`disused`, `was:shop`, ...) or `opening_hours=off` says it is not open."""
    closed = frozenset(closed_keys)
    if tags.get("opening_hours", "").strip().lower() == "off":
        return True
    return any(k in closed or k.split(":", 1)[0] in closed for k in tags)


def months_before(day: date, months: int) -> date:
    """The same day `months` earlier (clamped to the month's last day)."""
    index = day.year * 12 + day.month - 1 - months
    year, month = divmod(index, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


# --------------------------------------------------------------------------- #
# Parsed records (what `sources/places.py` produces)
# --------------------------------------------------------------------------- #
class Evidence(StrictFrozenModel):
    """A record in a stored snapshot: the literal quote and the point it states."""

    snapshot_id: int
    quote: str
    geo: Geo


class DohmhRow(StrictFrozenModel):
    """One CSV row of the restaurant inspection dataset (columns used only). Several rows
    per inspection (one per violation) and several inspections per `camis`."""

    camis: str
    name: str
    geo: Geo | None  # None: blank or 0 coordinates
    cuisine: str
    inspection_date: date | None
    grade: str
    grade_date: date | None
    snapshot_id: int
    line: str  # the literal CSV line


class OsmFeature(StrictFrozenModel):
    """One Overpass element (a node, or a way/relation with its `center`)."""

    osm_type: Literal["node", "way", "relation"]
    osm_id: int
    name: str
    geo: Geo
    tags: dict[str, str]
    snapshot_id: int
    quote: str  # the element, as written in the response

    @property
    def ref(self) -> str:
        return f"{self.osm_type}/{self.osm_id}"


class WikidataItem(StrictFrozenModel):
    qid: str
    label: str | None
    geo: Geo | None
    snapshot_id: int
    quote: str | None  # label through coordinates, as written; None when either is missing


class NysStore(StrictFrozenModel):
    license: str
    name: str  # DBA name
    geo: Geo
    snapshot_id: int
    quote: str  # the CSV line


class PlacesData(StrictFrozenModel):
    """Everything one places pass reads, parsed once per run."""

    dohmh: list[DohmhRow] = []
    osm_food: list[OsmFeature] = []
    osm_attractions: list[OsmFeature] = []
    osm_grocery: list[OsmFeature] = []
    wikidata: dict[str, WikidataItem] = {}
    nys: list[NysStore] = []


# --------------------------------------------------------------------------- #
# Candidates
# --------------------------------------------------------------------------- #
class Candidate(StrictFrozenModel):
    """A place that passed eligibility, with its claim-source record and, when a second
    publisher agrees, its cross-check record (`check`; None = `single_source`)."""

    kind: PlaceKind
    name: str  # as shown: the OSM name
    key: str  # normalized comparison form
    source_id: str  # camis, or OSM ref
    geo: Geo  # the claim source's point
    claim: Evidence
    check: Evidence | None = None
    cuisine: str | None = None  # DOHMH description (restaurants)
    grade: str | None = None  # latest letter grade of a DOHMH place
    grade_date: date | None = None
    grade_evidence: Evidence | None = None


class IndexStats(StrictFrozenModel):
    """What `build_index` dropped, for the run summary (counts only)."""

    dohmh_places: int = 0
    no_coords: int = 0
    not_operating: int = 0
    osm_closed: int = 0
    osm_unnamed: int = 0
    no_wikidata: int = 0


class PlacesIndex(StrictFrozenModel):
    candidates: list[Candidate]
    osm_only: list[tuple[PlaceKind, Geo]]  # OSM food features no DOHMH place matched
    stats: IndexStats


class _Pt(StrictFrozenModel):
    ident: str
    key: str
    geo: Geo
    order: tuple[int, str]  # tie-break among equally near partners


def _cell(g: Geo) -> tuple[int, int]:
    return math.floor(g.lat / _CELL_DEG), math.floor(g.lng / _CELL_DEG)


def _name_tier(a: str, b: str) -> int | None:
    """0 if the normalized names are equal, 1 if the shorter's words are the first words of the
    longer ('dig' ~ 'dig inn', never 'dig' ~ 'digital'), else None."""
    wa, wb = a.split(), b.split()
    if wa == wb:
        return 0
    short, long = (wa, wb) if len(wa) < len(wb) else (wb, wa)
    return 1 if short and long[: len(short)] == short else None


def match_nearest(left: Sequence[_Pt], right: Sequence[_Pt], radius_m: float) -> dict[str, str]:
    """One-to-one: normalized names equal or a whole-word prefix of one another, within `radius_m`.
    Exact-name pairs first, then prefix pairs; inside a tier nearest first, then the lowest
    `order` of the right side (the lowest OSM id), then the left's. Returns left -> right."""
    if radius_m > MAX_MATCH_RADIUS_M:
        raise ValueError(f"match radius {radius_m} m is over {MAX_MATCH_RADIUS_M} m")
    grid: dict[tuple[int, int], list[_Pt]] = defaultdict(list)
    for r in right:
        grid[_cell(r.geo)].append(r)
    pairs: list[tuple[int, float, tuple[int, str], tuple[int, str], str, str]] = []
    for item in left:
        cx, cy = _cell(item.geo)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for other in grid.get((cx + dx, cy + dy), ()):
                    tier = _name_tier(item.key, other.key)
                    if tier is None:
                        continue
                    d = haversine_m(item.geo, other.geo)
                    if d <= radius_m:
                        pairs.append((tier, d, other.order, item.order, item.ident, other.ident))
    pairs.sort()
    used_left: set[str] = set()
    used_right: set[str] = set()
    out: dict[str, str] = {}
    for _, _, _, _, li, ri in pairs:
        if li in used_left or ri in used_right:
            continue
        used_left.add(li)
        used_right.add(ri)
        out[li] = ri
    return out


# --------------------------------------------------------------------------- #
# DOHMH
# --------------------------------------------------------------------------- #
class DohmhPlace(StrictFrozenModel):
    camis: str
    name: str
    geo: Geo
    cuisine: str
    claim: Evidence  # the latest row
    grade: str | None
    grade_date: date | None
    grade_evidence: Evidence | None


def reduce_dohmh(
    rows: Iterable[DohmhRow], as_of: date, operating_months: int
) -> tuple[list[DohmhPlace], IndexStats]:
    """One record per `camis`: the latest inspection row; the grade is the one on the latest row
    that has a grade. Operating iff the latest inspection is within `operating_months` of
    `as_of`. A place with no coordinates on any row is dropped and counted."""
    by_camis: dict[str, list[tuple[int, DohmhRow]]] = defaultdict(list)
    for i, row in enumerate(rows):
        by_camis[row.camis].append((i, row))
    cutoff = months_before(as_of, operating_months)
    out: list[DohmhPlace] = []
    no_coords = not_operating = 0
    for camis in sorted(by_camis):
        items = by_camis[camis]

        def recency(item: tuple[int, DohmhRow]) -> tuple[date, date, int]:
            row = item[1]
            return (row.inspection_date or date.min, row.grade_date or date.min, item[0])

        latest = max(items, key=recency)[1]
        if (latest.inspection_date or date.min) < cutoff:
            not_operating += 1
            continue
        located = [it for it in items if it[1].geo is not None]
        if not located:
            no_coords += 1
            continue
        pinned = max(located, key=recency)[1]
        assert pinned.geo is not None
        graded = [it for it in items if it[1].grade.strip()]
        best = max(graded, key=recency)[1] if graded else None
        grade_ev = None
        if best is not None:
            grade_ev = Evidence(
                snapshot_id=best.snapshot_id, quote=best.line, geo=best.geo or pinned.geo
            )
        out.append(
            DohmhPlace(
                camis=camis,
                name=latest.name,
                geo=pinned.geo,
                cuisine=latest.cuisine,
                claim=Evidence(snapshot_id=pinned.snapshot_id, quote=pinned.line, geo=pinned.geo),
                grade=None if best is None else best.grade.strip().upper(),
                grade_date=None if best is None else (best.grade_date or best.inspection_date),
                grade_evidence=grade_ev,
            )
        )
    return out, IndexStats(dohmh_places=len(out), no_coords=no_coords, not_operating=not_operating)


# --------------------------------------------------------------------------- #
# Index
# --------------------------------------------------------------------------- #
def _osm_order(f: OsmFeature) -> tuple[int, str]:
    return (f.osm_id, f.osm_type)


def _usable_osm(
    features: Iterable[OsmFeature], cfg: PlacesConfig, stats: dict[str, int]
) -> list[OsmFeature]:
    out: list[OsmFeature] = []
    for f in features:
        if not f.name.strip():
            stats["osm_unnamed"] += 1
        elif osm_closed(f.tags, cfg.closed_keys):
            stats["osm_closed"] += 1
        else:
            out.append(f)
    return out


def build_index(data: PlacesData, cfg: PlacesConfig, as_of: date) -> PlacesIndex:
    """Eligibility and the global second-source matches, once per run."""
    places, dohmh_stats = reduce_dohmh(data.dohmh, as_of, cfg.operating_months)
    counters = {"osm_closed": 0, "osm_unnamed": 0, "no_wikidata": 0}
    candidates: list[Candidate] = []
    osm_only: list[tuple[PlaceKind, Geo]] = []

    # food: DOHMH claims, OSM cross-checks
    amenities = set(cfg.food_amenities())
    food = [
        f for f in _usable_osm(data.osm_food, cfg, counters) if f.tags.get("amenity") in amenities
    ]
    by_ref = {f.ref: f for f in food}
    matched = match_nearest(
        [
            _Pt(ident=p.camis, key=normalize_place_name(p.name), geo=p.geo, order=(0, p.camis))
            for p in places
        ],
        [
            _Pt(ident=f.ref, key=normalize_place_name(f.name), geo=f.geo, order=_osm_order(f))
            for f in food
        ],
        cfg.match_radius_m,
    )
    cafe_cuisines = {normalize_text(c) for c in cfg.cafe_cuisines}
    bar = set(cfg.category(PlaceKind.BAR).osm)
    grade_needed = cfg.category(PlaceKind.RESTAURANT).require_grade
    taken = set(matched.values())
    for p in places:
        osm = by_ref.get(matched.get(p.camis, ""))
        if normalize_text(p.cuisine) in cafe_cuisines:
            kind = PlaceKind.CAFE
        elif osm is not None and osm.tags.get("amenity") in bar:
            kind = PlaceKind.BAR
        else:
            kind = PlaceKind.RESTAURANT
        if kind is PlaceKind.RESTAURANT and grade_needed is not None and p.grade != grade_needed:
            continue
        shown = osm.name if osm is not None else _title(p.name)
        candidates.append(
            Candidate(
                kind=kind,
                name=shown,
                key=normalize_place_name(shown),
                source_id=p.camis,
                geo=p.geo,
                claim=p.claim,
                check=None
                if osm is None
                else Evidence(snapshot_id=osm.snapshot_id, quote=osm.quote, geo=osm.geo),
                cuisine=p.cuisine,
                grade=p.grade,
                grade_date=p.grade_date,
                grade_evidence=p.grade_evidence,
            )
        )
    for f in food:
        if f.ref not in taken:
            amenity = f.tags.get("amenity", "")
            if amenity in cfg.category(PlaceKind.CAFE).osm:
                osm_only.append((PlaceKind.CAFE, f.geo))
            elif amenity in bar:
                osm_only.append((PlaceKind.BAR, f.geo))
            else:
                osm_only.append((PlaceKind.RESTAURANT, f.geo))

    # attractions: OSM claims, Wikidata cross-checks
    att = cfg.category(PlaceKind.ATTRACTION)
    allowed_att = set(att.tags.get("tourism", []))
    for f in _usable_osm(data.osm_attractions, cfg, counters):
        if f.tags.get("tourism") not in allowed_att:
            continue
        qid = f.tags.get("wikidata")
        if att.require_wikidata and not valid_wikidata(qid):
            counters["no_wikidata"] += 1
            continue
        item = data.wikidata.get(qid or "")
        check = None
        if item is not None and item.label and item.geo is not None and item.quote:
            near = haversine_m(f.geo, item.geo) <= (att.wikidata_radius_m or 0.0)
            if near and normalize_place_name(item.label) == normalize_place_name(f.name):
                check = Evidence(snapshot_id=item.snapshot_id, quote=item.quote, geo=item.geo)
        candidates.append(_osm_candidate(f, PlaceKind.ATTRACTION, check))

    # grocery: OSM claims, NYS licensed stores cross-check
    groc = cfg.category(PlaceKind.GROCERY)
    shops = set(groc.tags.get("shop", []))
    stores = [
        f for f in _usable_osm(data.osm_grocery, cfg, counters) if f.tags.get("shop") in shops
    ]
    nys_by_license = {s.license: s for s in data.nys}
    hit = match_nearest(
        [
            _Pt(ident=f.ref, key=normalize_place_name(f.name), geo=f.geo, order=_osm_order(f))
            for f in stores
        ],
        [
            _Pt(ident=s.license, key=normalize_place_name(s.name), geo=s.geo, order=(0, s.license))
            for s in data.nys
        ],
        groc.match_radius_m or cfg.match_radius_m,
    )
    for f in stores:
        s = nys_by_license.get(hit.get(f.ref, ""))
        check = None if s is None else Evidence(snapshot_id=s.snapshot_id, quote=s.quote, geo=s.geo)
        candidates.append(_osm_candidate(f, PlaceKind.GROCERY, check))

    stats = dohmh_stats.model_copy(update=counters)
    return PlacesIndex(candidates=candidates, osm_only=osm_only, stats=stats)


def _osm_candidate(f: OsmFeature, kind: PlaceKind, check: Evidence | None) -> Candidate:
    return Candidate(
        kind=kind,
        name=f.name,
        key=normalize_place_name(f.name),
        source_id=f.ref,
        geo=f.geo,
        claim=Evidence(snapshot_id=f.snapshot_id, quote=f.quote, geo=f.geo),
        check=check,
    )


def _title(dba: str) -> str:
    """DOHMH names are upper case: 'JOE'S PIZZA' -> "Joe's Pizza" (only for single-source
    places, which are never shown)."""
    return " ".join(w.capitalize() for w in dba.split())


# --------------------------------------------------------------------------- #
# Selection
# --------------------------------------------------------------------------- #
class Counts(StrictFrozenModel):
    found: int = 0  # eligible, inside the window
    matched: int = 0  # two publishers agree
    shown: int = 0
    single_source: int = 0  # eligible but one publisher only: never claimed
    osm_only: int = 0  # (food) OSM features no DOHMH place matched


class Chosen(StrictFrozenModel):
    candidate: Candidate
    distance_m: float
    walk_minutes: int  # from the claim source's point
    check_walk_minutes: int  # from the cross-check record's point


class Selection(StrictFrozenModel):
    chosen: list[Chosen]
    counts: dict[PlaceKind, Counts]


def select(index: PlacesIndex, hotel: Geo, cfg: PlacesConfig) -> Selection:
    """The places shown for one hotel: inside the walk window, matched by a second publisher,
    one per `(kind, name)` (nearest branch), at most one per cuisine for restaurants, then the
    category cap; order `walk_minutes, distance_m, name, source id`."""
    counts: dict[PlaceKind, Counts] = {k: Counts() for k in CATEGORY_ORDER}
    near: dict[PlaceKind, list[tuple[Candidate, float, int]]] = defaultdict(list)
    for c in index.candidates:
        d = haversine_m(hotel, c.geo)
        w = walk_minutes(d)
        if w <= cfg.window_minutes:
            near[c.kind].append((c, d, w))
    osm_only: dict[PlaceKind, int] = defaultdict(int)
    for kind, geo in index.osm_only:
        if walk_minutes(haversine_m(hotel, geo)) <= cfg.window_minutes:
            osm_only[kind] += 1

    chosen: list[Chosen] = []
    for kind in CATEGORY_ORDER:
        cat = cfg.category(kind)
        pool = sorted(near[kind], key=lambda t: (t[2], t[1], t[0].key, t[0].source_id))
        two = [t for t in pool if t[0].check is not None]
        seen_names: set[str] = set()
        seen_cuisine: set[str] = set()
        picked: list[Chosen] = []
        for c, d, w in two:
            if c.key in seen_names:
                continue
            cuisine = normalize_text(c.cuisine or "")
            if cat.one_per_cuisine and cuisine in seen_cuisine:
                continue
            seen_names.add(c.key)
            seen_cuisine.add(cuisine)
            check = c.check
            assert check is not None
            picked.append(
                Chosen(
                    candidate=c,
                    distance_m=d,
                    walk_minutes=w,
                    check_walk_minutes=walk_minutes(haversine_m(hotel, check.geo)),
                )
            )
            if len(picked) == cat.max:
                break
        chosen += picked
        counts[kind] = Counts(
            found=len(pool),
            matched=len(two),
            shown=len(picked),
            single_source=len(pool) - len(two),
            osm_only=osm_only[kind],
        )
    return Selection(chosen=chosen, counts=counts)
