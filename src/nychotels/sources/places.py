"""Open-data extracts for local places (spec 15): what to download, how to read it, where it is.

`refresh_places` (CLI `hotels sources refresh-places`) downloads, through `sources/fetcher.py`
only, so every response is a snapshot under `var/snapshots/` (never committed):

- DOHMH Restaurant Inspection Results (NYC Open Data, Socrata): Manhattan, inspections of the
  last 13 months, the columns we use, paged at 50,000 rows (`$limit/$offset`);
- NYS Retail Food Stores (data.ny.gov, Socrata): county NEW YORK, paged;
- OpenStreetMap through Overpass: one request per category group (food, attractions, grocery)
  over the Manhattan bounding box, `out center tags`;
- Wikidata `Special:EntityData/Qnnn.json`, one item per OSM attraction that names one.

Parsers keep each record's literal slice of its snapshot (a CSV line, an Overpass element, the
Wikidata label-through-coordinates span) as the quote a claim cites. `find_snapshots` locates the
newest complete set and refuses one older than `[places] snapshot_stale_days`; `load_places`
parses it into `domain.places.PlacesData`.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from urllib.parse import quote

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import Geo, PlaceKind
from nychotels.domain.places import (
    DOHMH_FIELDS,
    DohmhRow,
    NysStore,
    OsmFeature,
    PlacesConfig,
    PlacesData,
    WikidataItem,
    months_before,
    valid_wikidata,
)
from nychotels.settings import PlacesSettings
from nychotels.sources.fetcher import Fetcher, FetchFailed, FetchRefused
from nychotels.sources.snapshots import Snapshot, SnapshotStore

DOHMH_HOST = "https://data.cityofnewyork.us"
DOHMH_DATASET = (
    "43nn-pn8j"  # DOHMH New York City Restaurant Inspection Results (confirmed 2026-12-02)
)
NYS_HOST = "https://data.ny.gov"
NYS_DATASET = "9a8c-vfzj"  # Retail Food Stores, NYS Dept. of Agriculture and Markets
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
WIKIDATA_ENTITY = "https://www.wikidata.org/wiki/Special:EntityData/{qid}.json"
PAGE_ROWS = 50_000
MANHATTAN_BBOX = (40.6995, -74.0200, 40.8830, -73.9060)  # south, west, north, east
INSPECTION_MONTHS = 13  # a year of operation plus a month of slack
DOHMH_COLUMNS = ",".join(DOHMH_FIELDS)
NYS_COLUMNS = "county,license_number,dba_name,street_number,street_name,zip_code,georeference"
MAX_WIKIDATA_SPAN = 20_000  # chars of label-through-coordinates quote
OVERPASS_ATTEMPTS = 3
OVERPASS_RETRY_S = 30.0

type Group = Literal["food", "attractions", "grocery"]
GROUPS: tuple[Group, ...] = ("food", "attractions", "grocery")


class PlacesDataError(ValueError):
    """A downloaded file is not in the shape this module reads."""


# --------------------------------------------------------------------------- #
# Requests (pure)
# --------------------------------------------------------------------------- #
def _query(params: list[tuple[str, str]]) -> str:
    """`k=v&...` with `$` kept literal (Socrata) and everything else percent-encoded."""
    return "&".join(f"{k}={quote(v, safe=',()')}" for k, v in params)


def dohmh_prefix() -> str:
    return f"{DOHMH_HOST}/resource/{DOHMH_DATASET}.csv?"


def dohmh_url(as_of: date, offset: int) -> str:
    """One page of the extract: Manhattan, inspections from the first of the month 13 months
    before `as_of`, ordered so a `camis` is contiguous."""
    cutoff = months_before(as_of, INSPECTION_MONTHS).replace(day=1)
    return dohmh_prefix() + _query(
        [
            ("$select", DOHMH_COLUMNS),
            ("$where", f"boro='Manhattan' AND inspection_date >= '{cutoff.isoformat()}T00:00:00'"),
            ("$order", "camis,inspection_date"),
            ("$limit", str(PAGE_ROWS)),
            ("$offset", str(offset)),
        ]
    )


def nys_url(offset: int) -> str:
    return f"{NYS_HOST}/resource/{NYS_DATASET}.csv?" + _query(
        [
            ("$select", NYS_COLUMNS),
            ("$where", "county='NEW YORK'"),
            ("$order", "license_number"),
            ("$limit", str(PAGE_ROWS)),
            ("$offset", str(offset)),
        ]
    )


def overpass_query(cfg: PlacesConfig, group: Group) -> str:
    """The Overpass QL of one category group, tags from `config/places.yaml`."""
    kinds = {
        "food": (PlaceKind.RESTAURANT, PlaceKind.CAFE, PlaceKind.BAR),
        "attractions": (PlaceKind.ATTRACTION,),
        "grocery": (PlaceKind.GROCERY,),
    }[group]
    tags: dict[str, set[str]] = {}
    for kind in kinds:
        for key, values in cfg.category(kind).osm_tags().items():
            tags.setdefault(key, set()).update(values)
    south, west, north, east = MANHATTAN_BBOX
    box = f"({south},{west},{north},{east})"
    clauses = "".join(
        f'nwr["{key}"~"^({"|".join(sorted(values))})$"]{box};'
        for key, values in sorted(tags.items())
    )
    return f"[out:json][timeout:240];({clauses});out center tags;"


def overpass_url(cfg: PlacesConfig, group: Group) -> str:
    return f"{OVERPASS_URL}?data={quote(overpass_query(cfg, group), safe='')}"


def _qids(features: list[OsmFeature]) -> list[str]:
    """The distinct Wikidata ids (valid ones only) the OSM features name."""
    return sorted({q for f in features if (q := f.tags.get("wikidata")) and valid_wikidata(q)})


def wikidata_url(qid: str) -> str:
    return WIKIDATA_ENTITY.format(qid=qid)


# --------------------------------------------------------------------------- #
# Parsers (pure)
# --------------------------------------------------------------------------- #
def _csv_rows(body: str, required: Collection[str]) -> list[tuple[dict[str, str], str]]:
    """(row by header name, the literal line) for each one-line record. A record whose field
    count differs from the header's is skipped."""
    lines = body.splitlines()
    if not lines:
        return []
    header = next(csv.reader([lines[0]]))
    missing = set(required) - set(header)
    if missing:
        raise PlacesDataError(f"missing columns {sorted(missing)}")
    out: list[tuple[dict[str, str], str]] = []
    for line in lines[1:]:
        cells = next(csv.reader([line]), [])
        if len(cells) == len(header):
            out.append((dict(zip(header, cells, strict=True)), line))
    return out


def _point(lat: str, lng: str) -> Geo | None:
    """None for blank, zero or unparseable coordinates."""
    try:
        la, ln = float(lat), float(lng)
    except ValueError:
        return None
    if la == 0 or ln == 0 or not (-90 <= la <= 90 and -180 <= ln <= 180):
        return None
    return Geo(lat=la, lng=ln)


def _day(raw: str) -> date | None:
    try:
        return date.fromisoformat(raw[:10]) if raw.strip() else None
    except ValueError:
        return None


def parse_dohmh(body: str, snapshot_id: int) -> list[DohmhRow]:
    """DOHMH CSV: quoted fields, blank grade and blank coordinates all read."""
    need = DOHMH_COLUMNS.split(",")
    return [
        DohmhRow(
            camis=r["camis"],
            name=r["dba"],
            geo=_point(r["latitude"], r["longitude"]),
            cuisine=r["cuisine_description"],
            inspection_date=_day(r["inspection_date"]),
            grade=r["grade"],
            grade_date=_day(r["grade_date"]),
            snapshot_id=snapshot_id,
            line=line,
        )
        for r, line in _csv_rows(body, need)
        if r["camis"].strip() and r["dba"].strip()
    ]


def parse_nys(body: str, snapshot_id: int) -> list[NysStore]:
    """NYS Retail Food Stores CSV: `georeference` is `POINT (lng lat)`."""
    out: list[NysStore] = []
    for r, line in _csv_rows(body, {"license_number", "dba_name", "georeference"}):
        m = re.match(r"\s*POINT\s*\(\s*(-?[\d.]+)\s+(-?[\d.]+)\s*\)", r["georeference"])
        geo = _point(m[2], m[1]) if m else None
        if geo is not None and r["dba_name"].strip() and r["license_number"].strip():
            out.append(
                NysStore(
                    license=r["license_number"],
                    name=r["dba_name"],
                    geo=geo,
                    snapshot_id=snapshot_id,
                    quote=line,
                )
            )
    return out


def parse_overpass(body: str, snapshot_id: int) -> list[OsmFeature]:
    """Overpass `[out:json]`: nodes, and ways/relations through their `center`. An element with
    no name, no point or odd tags is skipped. The quote is the element as written."""
    marker = body.find('"elements"')
    if marker < 0:
        raise PlacesDataError("no elements array in the Overpass response")
    pos = body.find("[", marker) + 1
    decoder = json.JSONDecoder()
    out: list[OsmFeature] = []
    while True:
        while pos < len(body) and body[pos] in " \t\r\n,":
            pos += 1
        if pos >= len(body) or body[pos] == "]":
            break
        element, end = decoder.raw_decode(body, pos)
        quote_text = body[pos:end]
        pos = end
        feature = _osm_feature(element, quote_text, snapshot_id)
        if feature is not None:
            out.append(feature)
    return out


def _osm_feature(element: object, quote_text: str, snapshot_id: int) -> OsmFeature | None:
    if not isinstance(element, dict):
        return None
    kind, ident = element.get("type"), element.get("id")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if kind not in ("node", "way", "relation") or not isinstance(ident, int):
        return None
    where = element if kind == "node" else element.get("center")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(where, dict):
        return None
    lat, lng = where.get("lat"), where.get("lon")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    raw_tags = element.get("tags", {})  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(lat, int | float) or not isinstance(lng, int | float):
        return None
    if not isinstance(raw_tags, dict):
        return None
    tags = {str(k): str(v) for k, v in raw_tags.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    return OsmFeature(
        osm_type=kind,
        osm_id=ident,
        name=tags.get("name", ""),
        geo=Geo(lat=float(lat), lng=float(lng)),
        tags=tags,
        snapshot_id=snapshot_id,
        quote=quote_text,
    )


_EN_LABEL = re.compile(r'"en"\s*:\s*\{\s*"language"\s*:\s*"en"\s*,\s*"value"\s*:')
_LAT = re.compile(r'"latitude"\s*:\s*-?\d+(?:\.\d+)?')
_LNG = re.compile(r'"longitude"\s*:\s*-?\d+(?:\.\d+)?')


def parse_wikidata(body: str, snapshot_id: int, qid: str) -> WikidataItem:
    """The item's English label and its first coordinate (P625). The quote runs from the label
    to the end of the coordinate, as written; it is None when either is missing or the span
    is unreasonably long. An item that is not valid JSON has neither."""
    empty = WikidataItem(qid=qid, label=None, geo=None, snapshot_id=snapshot_id, quote=None)
    try:
        entity = json.loads(body)["entities"][qid]
        label = entity["labels"]["en"]["value"]
        value = entity["claims"]["P625"][0]["mainsnak"]["datavalue"]["value"]
        geo = _point(str(value["latitude"]), str(value["longitude"]))
    except (KeyError, IndexError, TypeError, ValueError):
        return empty
    if not isinstance(label, str):
        return empty
    start = _EN_LABEL.search(body)
    p625 = body.find('"P625"')
    if start is None or p625 < 0 or geo is None:
        return empty.model_copy(update={"label": label, "geo": geo})
    lat, lng = _LAT.search(body, p625), _LNG.search(body, p625)
    if lat is None or lng is None:
        return empty.model_copy(update={"label": label, "geo": geo})
    end = max(lat.end(), lng.end())
    span = body[start.start() : end]
    ok = start.start() < p625 and len(span) <= MAX_WIKIDATA_SPAN
    return WikidataItem(
        qid=qid, label=label, geo=geo, snapshot_id=snapshot_id, quote=span if ok else None
    )


# --------------------------------------------------------------------------- #
# Download
# --------------------------------------------------------------------------- #
class DatasetReport(FrozenModel):
    """What one dataset's refresh did (counts and sizes; never body text)."""

    name: str
    status: Literal["downloaded", "fresh", "failed"]
    snapshots: int = 0
    bytes: int = 0
    newest: datetime | None = None
    detail: str = ""


class RefreshReport(FrozenModel):
    datasets: list[DatasetReport]

    @property
    def failed(self) -> bool:
        return any(d.status == "failed" for d in self.datasets)


def _recent(retrieved: datetime, days: int, now: datetime) -> bool:
    return now - retrieved < timedelta(days=days)


def _size(store: SnapshotStore, snapshot_id: int) -> int:
    return len(store.raw(snapshot_id).encode("utf-8"))


async def _get(
    fetcher: Fetcher, url: str, *, attempts: int = 1, wait: Callable[[float], Awaitable[None]]
) -> Snapshot | str:
    """Fetch `url` (never from the cache); the snapshot, or why it failed."""
    why = ""
    for attempt in range(attempts):
        result = await fetcher.fetch(url, force=True)
        if isinstance(result, Snapshot):
            return result
        why = f"{result.reason} {result.detail}".strip()
        if isinstance(result, FetchRefused) or (
            isinstance(result, FetchFailed) and result.reason not in ("http_status", "network")
        ):
            break
        if attempt + 1 < attempts:
            await wait(OVERPASS_RETRY_S)
    return why


@dataclass
class _Run:
    fetcher: Fetcher
    store: SnapshotStore
    cfg: PlacesConfig
    settings: PlacesSettings
    now: datetime
    force: bool
    reports: list[DatasetReport] = field(default_factory=list[DatasetReport])

    async def paged(
        self, name: str, url_for: Callable[[int], str], fresh: tuple[int, datetime] | None
    ) -> None:
        """A Socrata CSV in pages of `PAGE_ROWS`, stopping at a short page. `fresh` (page-0
        snapshot id, its time) says an extract younger than the limit exists."""
        if fresh is not None and not self.force:
            sid, when = fresh
            self.reports.append(
                DatasetReport(
                    name=name, status="fresh", snapshots=1, newest=when, detail=f"snapshot {sid}"
                )
            )
            return
        total, count, newest = 0, 0, self.now
        offset = 0
        while True:
            got = await _get(self.fetcher, url_for(offset), wait=self.fetcher.clock.sleep)
            if isinstance(got, str):
                self.reports.append(
                    DatasetReport(name=name, status="failed", snapshots=count, detail=got)
                )
                return
            count += 1
            total += _size(self.store, got.id)
            newest = got.retrieved_at
            rows = len(_csv_rows(self.store.raw(got.id), set()))
            if rows < PAGE_ROWS:
                break
            offset += PAGE_ROWS
        self.reports.append(
            DatasetReport(
                name=name, status="downloaded", snapshots=count, bytes=total, newest=newest
            )
        )

    async def overpass(self, group: Group) -> list[OsmFeature]:
        name = f"osm-{group}"
        url = overpass_url(self.cfg, group)
        have = self.store.snapshots.latest(url)
        if (
            have is not None
            and not self.force
            and _recent(have.retrieved_at, self.settings.snapshot_max_age_days, self.now)
        ):
            self.reports.append(
                DatasetReport(
                    name=name,
                    status="fresh",
                    snapshots=1,
                    newest=have.retrieved_at,
                    detail=f"snapshot {have.id}",
                )
            )
            return parse_overpass(self.store.raw(have.id), have.id)
        got = await _get(
            self.fetcher, url, attempts=OVERPASS_ATTEMPTS, wait=self.fetcher.clock.sleep
        )
        if isinstance(got, str):
            self.reports.append(DatasetReport(name=name, status="failed", detail=got))
            return []
        self.reports.append(
            DatasetReport(
                name=name,
                status="downloaded",
                snapshots=1,
                bytes=_size(self.store, got.id),
                newest=got.retrieved_at,
            )
        )
        return parse_overpass(self.store.raw(got.id), got.id)

    async def wikidata(self, features: list[OsmFeature]) -> None:
        qids = _qids(features)
        got = fresh = failed = total = 0
        for qid in qids:
            url = wikidata_url(qid)
            have = self.store.snapshots.latest(url)
            if (
                have is not None
                and not self.force
                and _recent(have.retrieved_at, self.settings.snapshot_max_age_days, self.now)
            ):
                fresh += 1
                continue
            result = await _get(self.fetcher, url, wait=self.fetcher.clock.sleep)
            if isinstance(result, str):
                failed += 1
            else:
                got += 1
                total += _size(self.store, result.id)
        self.reports.append(
            DatasetReport(
                name="wikidata",
                status="failed"
                if failed and not (got + fresh)
                else "downloaded"
                if got
                else "fresh",
                snapshots=got + fresh,
                bytes=total,
                detail=f"{len(qids)} items: {got} downloaded, {fresh} fresh, {failed} failed",
            )
        )


async def refresh_places(
    fetcher: Fetcher,
    cfg: PlacesConfig,
    settings: PlacesSettings,
    *,
    only: Literal["dohmh", "osm"] | None = None,
    force: bool = False,
    now: datetime | None = None,
) -> RefreshReport:
    """Download the extracts that are missing or older than `snapshot_max_age_days` (or all,
    with `force`). `only='dohmh'`: the two Socrata datasets (DOHMH, NYS retail food stores);
    `only='osm'`: Overpass and the Wikidata items it leads to."""
    when = now or datetime.now(UTC)
    run = _Run(fetcher, fetcher.store, cfg, settings, when, force)
    if only in (None, "dohmh"):
        as_of = when.date()
        first = fetcher.store.snapshots.latest_like(dohmh_prefix(), "&$offset=0")
        fresh_dohmh = (
            (first.id, first.retrieved_at)
            if first is not None
            and _recent(first.retrieved_at, settings.snapshot_max_age_days, when)
            else None
        )
        await run.paged("dohmh", lambda off: dohmh_url(as_of, off), fresh_dohmh)
        first = fetcher.store.snapshots.latest(nys_url(0))
        fresh_nys = (
            (first.id, first.retrieved_at)
            if first is not None
            and _recent(first.retrieved_at, settings.snapshot_max_age_days, when)
            else None
        )
        await run.paged("nys-retail-food", nys_url, fresh_nys)
    if only in (None, "osm"):
        for group in GROUPS:
            features = await run.overpass(group)
            if group == "attractions":
                await run.wikidata(features)
    return RefreshReport(datasets=run.reports)


# --------------------------------------------------------------------------- #
# Locate and load
# --------------------------------------------------------------------------- #
class PlacesSnapshots(FrozenModel):
    """The newest complete set of extracts."""

    dohmh: list[int]
    nys: list[int]
    osm: dict[str, int]  # group -> snapshot id
    oldest: datetime

    @property
    def ids(self) -> frozenset[int]:
        return frozenset([*self.dohmh, *self.nys, *self.osm.values()])


class SnapshotsMissing(FrozenModel):
    """Why the places pass cannot start (`hotels run` prints the first line)."""

    problems: list[str]


def find_snapshots(
    store: SnapshotStore, cfg: PlacesConfig, settings: PlacesSettings, now: datetime | None = None
) -> PlacesSnapshots | SnapshotsMissing:
    """The extracts `hotels sources refresh-places` stored: DOHMH and NYS pages, three Overpass
    responses. Missing or older than `snapshot_stale_days` -> `SnapshotsMissing`."""
    when = now or datetime.now(UTC)
    limit = timedelta(days=settings.snapshot_stale_days)
    problems: list[str] = []
    times: list[datetime] = []

    def take(name: str, row: object, sid: int | None, retrieved: datetime | None) -> int | None:
        if row is None or sid is None or retrieved is None:
            problems.append(f"{name}: no snapshot")
            return None
        times.append(retrieved)
        if when - retrieved > limit:
            problems.append(
                f"{name}: snapshot is {(when - retrieved).days} days old (limit {settings.snapshot_stale_days})"
            )
        return sid

    repo = store.snapshots
    dohmh: list[int] = []
    first = repo.latest_like(dohmh_prefix(), "&$offset=0")
    if first is None:
        take("dohmh", None, None, None)
    else:
        base = first.source.url[: -len("0")]
        offset = 0
        row = first
        while row is not None:
            if (sid := take("dohmh", row, row.id, row.retrieved_at)) is not None:
                dohmh.append(sid)
            offset += PAGE_ROWS
            row = repo.latest(f"{base}{offset}")
    nys: list[int] = []
    offset = 0
    row = repo.latest(nys_url(0))
    if row is None:
        take("nys-retail-food", None, None, None)
    while row is not None:
        if (sid := take("nys-retail-food", row, row.id, row.retrieved_at)) is not None:
            nys.append(sid)
        offset += PAGE_ROWS
        row = repo.latest(nys_url(offset))
    osm: dict[str, int] = {}
    for group in GROUPS:
        row = repo.latest(overpass_url(cfg, group))
        sid = take(
            f"osm-{group}",
            row,
            None if row is None else row.id,
            None if row is None else row.retrieved_at,
        )
        if sid is not None:
            osm[group] = sid
    if problems:
        return SnapshotsMissing(problems=problems)
    return PlacesSnapshots(dohmh=dohmh, nys=nys, osm=osm, oldest=min(times))


def load_places(store: SnapshotStore, snaps: PlacesSnapshots) -> PlacesData:
    """Parse the located extracts (and the cached Wikidata items of the OSM attractions)."""
    attractions = parse_overpass(store.raw(snaps.osm["attractions"]), snaps.osm["attractions"])
    wikidata: dict[str, WikidataItem] = {}
    for qid in _qids(attractions):
        row = store.snapshots.latest(wikidata_url(qid))
        if row is not None:
            wikidata[qid] = parse_wikidata(store.raw(row.id), row.id, qid)
    return PlacesData(
        dohmh=[r for sid in snaps.dohmh for r in parse_dohmh(store.raw(sid), sid)],
        nys=[r for sid in snaps.nys for r in parse_nys(store.raw(sid), sid)],
        osm_food=parse_overpass(store.raw(snaps.osm["food"]), snaps.osm["food"]),
        osm_attractions=attractions,
        osm_grocery=parse_overpass(store.raw(snaps.osm["grocery"]), snaps.osm["grocery"]),
        wikidata=wikidata,
    )


def literal_slice(body: str, quote_text: str) -> bool:
    """True when `quote_text` is a literal slice of `body` (whitespace-normalized): what a claim
    needs. Used by tests and the live check."""
    return " ".join(quote_text.split()) in " ".join(body.split())


def csv_header_ok(body: str) -> bool:
    """Whether a CSV body has a header line (for the report)."""
    return bool(next(csv.reader(io.StringIO(body)), []))
