"""Airport access (spec 16): estimated transit and car minutes from JFK, LGA and EWR to each
published hotel, computed from its accepted coordinates with the local OTP and OSRM engines.

Derived values, not claims: no model, verifier, gate, score or audit row is involved, and this
module never writes a projected column or a status. It writes only `core.hotel_airport_access`,
one transaction per hotel, so a failed hotel keeps its previous rows. `METHOD_VERSION` is bumped
by a human when the method, a destination or the EWR text changes (never for feed refreshes).
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from pydantic import Field
from sqlalchemy import Engine

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import AccessMode, Airport
from nychotels.domain.routing import EWR_TRANSIT_TEXT, AccessRow, RoutingConfig
from nychotels.paths import PROJECT_ROOT
from nychotels.routing.feeds import departure_at, load_feed_versions
from nychotels.routing.models import CarEngine, EngineDown, RoutingError, TransitEngine
from nychotels.routing.osrm import OsrmClient
from nychotels.routing.otp import OtpClient
from nychotels.settings import RoutingSettings
from nychotels.store.airport_repo import AirportAccessRepo, HotelPoint

METHOD_VERSION = "airports-2"  # airports-2: destinations are OSM element coordinates
ENGINES_DOWN = "routing engines not up: run make routing-build && make routing-up"
ROUTING_DIR = PROJECT_ROOT / "var" / "routing"
GEO_EPSILON = 5e-7  # hotels.lat/lng are numeric(9,6)


@dataclass(frozen=True)
class Engines:
    transit: TransitEngine
    car: CarEngine


class EnginesNotUp(RuntimeError):
    """An engine did not answer its health check; nothing was written."""

    def __init__(self, which: str | None = None) -> None:
        super().__init__(ENGINES_DOWN)
        self.which = which  # "otp" or "osrm"


class HotelReport(FrozenModel):
    slug: str
    rows: int = 0
    no_route: int = 0
    error: str | None = None


class ComputeReport(FrozenModel):
    hotels: list[HotelReport] = Field(default_factory=list[HotelReport])

    @property
    def rows(self) -> int:
        return sum(h.rows for h in self.hotels)

    @property
    def no_route(self) -> int:
        return sum(h.no_route for h in self.hotels)

    @property
    def errors(self) -> int:
        return sum(1 for h in self.hotels if h.error)


def default_engines(settings: RoutingSettings, cfg: RoutingConfig) -> Engines:
    return Engines(
        transit=OtpClient(
            settings.otp_base_url,
            itineraries=cfg.otp.itineraries,
            max_walk_m=cfg.otp.max_walk_distance_m,
            timeout_s=settings.timeout_s,
        ),
        car=OsrmClient(settings.osrm_base_url, timeout_s=settings.timeout_s),
    )


def check_engines(engines: Engines) -> None:
    """Ping both engines; `EnginesNotUp` when either is down."""
    for name, engine in (("otp", engines.transit), ("osrm", engines.car)):
        try:
            engine.ping()
        except EngineDown:
            raise EnginesNotUp(name) from None


def current_feeds(directory: Path | None = None) -> dict[str, Any] | None:
    try:
        return load_feed_versions(directory or ROUTING_DIR)
    except FileNotFoundError:
        return None


def _same_geo(hotel: HotelPoint, row: AccessRow) -> bool:
    return abs(row.geo_lat - hotel.lat) < GEO_EPSILON and abs(row.geo_lng - hotel.lng) < GEO_EPSILON


def stale(
    hotel: HotelPoint,
    rows: Sequence[AccessRow],
    current_feed_versions: dict[str, Any] | None,
    method_version: str,
) -> bool:
    """No rows; a stored method_version or feed_versions that differs; or accepted lat/lng that
    differ from the geo the rows were computed from. `current_feed_versions=None` (no build
    yet) skips the feed comparison."""
    if not rows:
        return True
    for r in rows:
        if r.method_version != method_version or not _same_geo(hotel, r):
            return True
        if current_feed_versions is not None and r.feed_versions != current_feed_versions:
            return True
    return False


def compute_hotel(
    hotel: HotelPoint,
    engines: Engines,
    cfg: RoutingConfig,
    feeds: dict[str, Any],
    depart: datetime,
    now: datetime,
) -> tuple[list[AccessRow], int]:
    """All rows for one hotel plus the count of no-route cases. Raises on any engine error."""
    transit, car = engines.transit, engines.car
    dest = (hotel.lat, hotel.lng)

    def row(
        airport: Airport,
        mode: AccessMode,
        minutes: int | None,
        transfers: int | None,
        summary: str | None,
    ) -> AccessRow:
        return AccessRow(
            airport=airport,
            mode=mode,
            minutes=minutes,
            transfers=transfers,
            route_summary=summary,
            geo_lat=hotel.lat,
            geo_lng=hotel.lng,
            computed_at=now,
            method_version=METHOD_VERSION,
            feed_versions=feeds,
            reference_departure=depart,
        )

    rows: list[AccessRow] = []
    no_route = 0
    for airport in Airport:
        d = cfg.destinations[airport]
        origin = (d.lat, d.lng)
        if airport is Airport.EWR:  # text only by owner decision: no NJT/PATH data, no OTP call
            rows.append(row(airport, AccessMode.TRANSIT, None, None, EWR_TRANSIT_TEXT))
        else:
            t = transit.plan(origin, dest, depart)
            if t is None:
                no_route += 1
            else:
                rows.append(
                    row(airport, AccessMode.TRANSIT, t.minutes, t.transfers, t.route_summary)
                )
        c = car.route(origin, dest)
        if c is None:
            no_route += 1
        else:
            rows.append(row(airport, AccessMode.CAR, c.minutes, None, None))
    return rows, no_route


def compute(
    engine: Engine,
    engines: Engines,
    cfg: RoutingConfig,
    *,
    slug: str | None = None,
    only_stale: bool = False,
    feeds_dir: Path | None = None,
    now: datetime | None = None,
    check: bool = True,
) -> ComputeReport:
    """Compute and store airport access. Raises `EnginesNotUp` (nothing written) when an engine
    is down, `FileNotFoundError` without a graph build, `LookupError` for `--hotel` on a hotel
    that is not published with accepted geo. A per-hotel failure is reported, not raised."""
    if check:
        check_engines(engines)
    feeds = current_feeds(feeds_dir)
    if feeds is None:
        raise FileNotFoundError("var/routing/feeds.json missing: run make routing-build")
    depart = departure_at(_reference_day(feeds), cfg.departure_time, cfg.timezone)
    stamp = now or datetime.now(UTC)
    with engine.connect() as conn:
        repo = AirportAccessRepo(conn)
        hotels = repo.eligible(slug)
        if slug and not hotels:
            status = repo.status_of(slug)
            if status is None:
                why = "no such hotel"
            elif status == "published":
                why = "no accepted geo claim"
            else:
                why = f"status is {status}"
            raise LookupError(f"{slug}: not published with accepted geo ({why})")
        existing = repo.rows_by_hotel()
    report: list[HotelReport] = []
    for hotel in hotels:
        if only_stale and not stale(hotel, existing.get(hotel.id, []), feeds, METHOD_VERSION):
            continue
        try:
            rows, no_route = compute_hotel(hotel, engines, cfg, feeds, depart, stamp)
            with engine.begin() as conn:
                AirportAccessRepo(conn).replace(hotel.id, rows)
            report.append(HotelReport(slug=hotel.slug, rows=len(rows), no_route=no_route))
        except (RoutingError, EngineDown) as e:
            report.append(HotelReport(slug=hotel.slug, error=str(e)[:200]))
    return ComputeReport(hotels=report)


def _reference_day(feeds: dict[str, Any]) -> date:
    return date.fromisoformat(str(feeds["reference_date"]))


def stale_hotels(engine: Engine, feeds_dir: Path | None = None) -> list[uuid.UUID]:
    """Ids of published hotels with accepted geo whose stored rows are out of date."""
    feeds = current_feeds(feeds_dir)
    with engine.connect() as conn:
        repo = AirportAccessRepo(conn)
        existing = repo.rows_by_hotel()
        return [
            h.id for h in repo.eligible() if stale(h, existing.get(h.id, []), feeds, METHOD_VERSION)
        ]


def stale_count(engine: Engine, feeds_dir: Path | None = None) -> int:
    return len(stale_hotels(engine, feeds_dir))


@dataclass(frozen=True)
class Routing:
    """What the airports pass needs: the two engines, the config and the graph build."""

    engines: Engines
    cfg: RoutingConfig
    feeds_dir: Path | None = None


def minutes_stats(values: Sequence[int]) -> tuple[int, int, int] | None:
    """(min, median, max) rounded; None for no values."""
    if not values:
        return None
    s = sorted(values)
    mid = s[len(s) // 2] if len(s) % 2 else math.ceil((s[len(s) // 2 - 1] + s[len(s) // 2]) / 2)
    return s[0], mid, s[-1]
