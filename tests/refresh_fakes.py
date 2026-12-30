"""A really published hotel in a committing database (spec 13 refresh and gate tests).

Agent claims are written through `Recorder` with real pages and runs: identity facts and
optional details on booking.com, supported by nyc.gov and expedia.com; system facts on the
geocoder / transit datasets, cross-checked by a second system source. Then the gate runs.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from evidence_fakes import EDISON
from pydantic import JsonValue
from sqlalchemy import Engine

from nychotels.domain.models import (
    AgentRole,
    AgentRunStart,
    EntityType,
    NewClaim,
    PlaceKind,
    SeedHotel,
)
from nychotels.evidence.record import Recorder, Rejected
from nychotels.pipeline import gate
from nychotels.settings import SourcesConfig, load_neighborhoods, load_settings, load_sources
from nychotels.sources.neighborhoods import seed_neighborhoods
from nychotels.sources.snapshots import SnapshotStore
from nychotels.store.hotel_repo import HotelRepo, NearbyPlaceRepo
from nychotels.store.pipeline_repo import AgentRunRepo

PAGE = """<html><body>
<p>Hotel Edison, 228 West 47th Street, New York, NY 10036.</p>
<p>Hotel Edison has 810 rooms. Check-in 4:00 PM. Check-out 11:00 AM.</p>
<p>Pets: dogs are welcome.</p>
<p>Hotel Edison is an independent hotel.</p>
</body></html>"""
QUOTES: dict[str, tuple[JsonValue, str]] = {
    "name": ("Hotel Edison", "Hotel Edison, 228 West 47th Street, New York, NY 10036."),
    "address_line1": (
        "228 West 47th Street",
        "Hotel Edison, 228 West 47th Street, New York, NY 10036.",
    ),
    "room_count": (810, "Hotel Edison has 810 rooms."),
    "check_in_time": ("16:00", "Check-in 4:00 PM."),
    "pets_allowed": ("yes", "Pets: dogs are welcome."),
    "brand": ("independent", "Hotel Edison is an independent hotel."),
}
DETAILS = ("room_count", "check_in_time", "pets_allowed", "brand")
FEES = ("mandatory_fee", "pet_fee")  # spec 17: also written by the details role
GEO: dict[str, JsonValue] = {"lat": 40.759340, "lng": -73.986120}
GEO_TEXT = "Hotel Edison point 40.75934, -73.98612 (GeoSearch)"
STATION = "Times Sq-42 St"
STATION_TEXT = "Times Sq-42 St, lines N Q R W 1 2 3 7, 40.7553, -73.9869"
GTFS_TEXT = "Times Sq-42 St stop: N Q R"  # the cross-check's own words (copies are collapsed)


@dataclass(frozen=True)
class Station:
    """The hotel's one station row as made before stations had complex ids."""

    name: str = STATION
    record: str = STATION_TEXT  # quoted by both claims
    check: str = GTFS_TEXT
    walk_minutes: int = 3
    lines: tuple[str, ...] = ("N", "Q", "R")


def gate_deps(engine: Engine, sources: SourcesConfig | None = None) -> gate.GateDeps:
    return gate.GateDeps(
        engine=engine,
        scoring=load_settings().scoring,
        sources=sources or load_sources(),
        neighborhoods=load_neighborhoods(),
        refresh_window_days=load_settings().refresh.window_days,
    )


def start(store_conn: object, role: AgentRole, hotel_id: uuid.UUID) -> uuid.UUID:
    return AgentRunRepo(store_conn).start(  # type: ignore[arg-type]
        AgentRunStart(
            agent_role=role,
            agent_version="t",
            prompt_version="t",
            model="none",
            trace_id=uuid.uuid4().hex,
            hotel_id=hotel_id,
        )
    )


def published_hotel(
    engine: Engine,
    tmp_path: Path,
    *,
    seed: SeedHotel = EDISON,
    page: str = PAGE,
    quotes: dict[str, tuple[JsonValue, str]] | None = None,
    own: str = "https://www.booking.com/hotel/edison",
    checks_at: tuple[str, str] = ("https://www.nyc.gov/edison", "https://www.expedia.com/e"),
    sources: SourcesConfig | None = None,
    geo_point: tuple[float, float] | None = None,
    near: Station = Station(),
) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    """Returns the hotel id and its claim ids by attribute; the hotel is `published`.
    `quotes` (attribute -> value, quote on `page`) defaults to Hotel Edison's facts."""
    ids: dict[str, uuid.UUID] = {}
    quotes = QUOTES if quotes is None else quotes
    with engine.begin() as conn:
        hoods = seed_neighborhoods(conn)
        hid = HotelRepo(conn).add_seeded(seed).id
        store = SnapshotStore(conn, sources or load_sources(), base_dir=tmp_path)
        rec = Recorder.from_session(conn, store.text, load_settings())

        def put(url: str, body: str) -> int:
            return store.put(url, body, "html", robots_allowed=True).id

        def claim(
            attribute: str,
            value: JsonValue,
            quote: str,
            snap: int,
            run: uuid.UUID,
            entity: EntityType = EntityType.HOTEL,
            entity_id: uuid.UUID | None = None,
        ) -> uuid.UUID:
            out = rec.record_claim(
                NewClaim(
                    hotel_id=hid,
                    entity_type=entity,
                    entity_id=entity_id or hid,
                    attribute=attribute,
                    value=value,
                    snapshot_id=snap,
                    evidence_excerpt=quote,
                    agent_run_id=run,
                )
            )
            assert not isinstance(out, Rejected), out
            ids[attribute] = out.id
            return out.id

        explorer = start(conn, AgentRole.EXPLORER, hid)
        details = start(conn, AgentRole.DETAILS, hid)
        verifier = start(conn, AgentRole.VERIFIER, hid)
        system = start(conn, AgentRole.SYSTEM, hid)
        own_snap = put(own, page)
        checks = [put(url, page) for url in checks_at]
        for attribute, (value, quote) in quotes.items():
            run = details if attribute in DETAILS + FEES else explorer
            cid = claim(attribute, value, quote, own_snap, run)
            for snap in checks:
                rec.record_check(cid, verifier, value, quote, snap, "states it")

        point: dict[str, JsonValue] = (
            GEO if geo_point is None else {"lat": geo_point[0], "lng": geo_point[1]}
        )
        geo_text = (
            GEO_TEXT if geo_point is None else f"point {geo_point[0]}, {geo_point[1]} (GeoSearch)"
        )
        geo_snap = put("https://geosearch.planninglabs.nyc/v2/search?edison", geo_text)
        osm_snap = put("https://nominatim.openstreetmap.org/search?edison", geo_text)
        geo = claim("geo", point, geo_text, geo_snap, system)
        rec.record_check(geo, system, point, geo_text, osm_snap, "agrees")
        hood = claim("neighborhood_id", hoods["midtown"], geo_text, geo_snap, system)
        rec.record_check(hood, system, hoods["midtown"], geo_text, osm_snap, "agrees")
        place = NearbyPlaceRepo(conn).add_candidate(hid, PlaceKind.SUBWAY_STATION, near.name)
        stations = put("https://data.ny.gov/stations.csv", near.record)
        gtfs = put("https://www.mta.info/gtfs/stops.txt", near.check)
        station: list[tuple[str, JsonValue]] = [
            ("walk_minutes", near.walk_minutes),
            ("lines", list(near.lines)),
        ]
        for attribute, value in station:
            cid = claim(
                attribute, value, near.record, stations, system, EntityType.NEARBY_PLACE, place
            )
            rec.record_check(cid, system, value, near.check, gtfs, "agrees")
    result = gate.evaluate(hid, gate_deps(engine, sources))
    assert result.decision.value == "published", result
    return hid, ids
