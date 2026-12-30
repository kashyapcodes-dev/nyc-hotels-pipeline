"""Three closest subway stations (issue #7): migration 022's schema, views and queue."""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path

from conftest import db_url_for_tests, recreate_database
from helpers import make_claim, make_hotel, make_run, make_snapshot, q, raises, verify
from sqlalchemy import Connection

from nychotels.domain.models import PlaceKind
from nychotels.store.db import MIGRATIONS_DIR, init_db
from nychotels.store.hotel_repo import NearbyPlaceRepo


def station(
    db: Connection,
    hotel: uuid.UUID,
    name: str = "23 St",
    *,
    distance: float | None = 100,
    complex_id: str | None = None,
    walk: int = 3,
    status: str = "verified",
    claim: str | None = "accepted",
) -> uuid.UUID:
    """A hand-made station row with (optionally) its two claims, each system-verified."""
    pid = q(
        db,
        "INSERT INTO core.nearby_places (hotel_id, kind, name, status, walk_minutes, lines,"
        " mta_complex_id, distance_m) VALUES (:h, 'subway_station', :n, CAST(:s AS"
        " core.entity_status), :w, '{N,R}', :c, :d) RETURNING id",
        h=hotel,
        n=name,
        s=status,
        w=walk,
        c=complex_id or str(uuid.uuid4()),
        d=distance,
    ).scalar_one()
    if claim:
        run = make_run(db, "system", hotel)
        for attr, value in (("walk_minutes", walk), ("lines", ["N", "R"])):
            snap = make_snapshot(db, f"https://mta.example/{pid}/{attr}", "mta.example")
            c = make_claim(db, hotel, run, snap, attr, value, "nearby_place", pid, claim)
            other = make_snapshot(db, f"https://osm.example/{pid}/{attr}", "osm.example")
            verify(db, c, run, other)
    return pid


def published_view(db: Connection, hotel: uuid.UUID) -> tuple[dict, list[dict]]:
    row = q(
        db,
        "SELECT nearest_subway, subway_stations FROM content.v_published_hotels WHERE id = :h",
        h=hotel,
    ).one()
    return row.nearest_subway, row.subway_stations


def closest(db: Connection, hotel: uuid.UUID) -> uuid.UUID | None:
    return q(
        db, "SELECT place_id FROM core.v_closest_station WHERE hotel_id = :h", h=hotel
    ).scalar_one_or_none()


def test_ac2_two_same_named_stations_are_two_entries(db: Connection) -> None:
    h = make_hotel(db, "h", "published")
    station(db, h, "23 St", distance=100, complex_id="1")
    station(db, h, "23 St", distance=200, complex_id="2")
    assert [s["name"] for s in published_view(db, h)[1]] == ["23 St", "23 St"]
    raises(
        db,
        "INSERT INTO core.nearby_places (hotel_id, kind, name, mta_complex_id)"
        " VALUES (:h, 'subway_station', 'x', '1')",
        "duplicate key",
        h=h,
    )
    cafe = "INSERT INTO core.nearby_places (hotel_id, kind, name) VALUES (:h, 'restaurant', 'C')"
    q(db, cafe, h=h)
    raises(db, cafe, "duplicate key", h=h)


def test_ac3_ac13_equal_walk_minutes_order_by_distance(db: Connection) -> None:
    h = make_hotel(db, "h", "published")
    station(db, h, "Far", distance=300.5, walk=2)
    station(db, h, "Near", distance=90, walk=2)
    station(db, h, "Unverified", distance=10, walk=1, status="candidate")
    nearest, stations = published_view(db, h)
    assert nearest == {"name": "Near", "lines": ["N", "R"], "walk_minutes": 2}
    assert stations == [
        {"name": n, "lines": ["N", "R"], "walk_minutes": 2} for n in ("Near", "Far")
    ]


def test_ac13_no_station_is_an_empty_list_and_distance_is_private(db: Connection) -> None:
    h = make_hotel(db, "h", "published")
    assert published_view(db, h) == (None, [])
    public = q(
        db,
        "SELECT count(*) FROM information_schema.columns"
        " WHERE table_schema = 'content' AND column_name = 'distance_m'",
    ).scalar_one()
    assert public == 0
    assert q(
        db, "SELECT has_table_privilege('app_pipeline', 'core.v_closest_station', 'SELECT')"
    ).scalar_one()


def test_closest_station_is_the_measured_one_else_a_live_legacy_row(db: Connection) -> None:
    h = make_hotel(db, "h", "published")
    station(db, h, "Dead legacy", distance=None, walk=1, claim="superseded")
    assert closest(db, h) is None
    legacy = station(db, h, "Legacy", distance=None, walk=5)
    assert closest(db, h) == legacy
    measured = station(db, h, "Measured", distance=400, walk=9, claim=None)
    assert closest(db, h) == measured


def test_ac10_provenance_names_each_station(db: Connection) -> None:
    h = make_hotel(db, "h", "published")
    station(db, h, "Near", distance=1)
    station(db, h, "Far", distance=2)
    rows = q(
        db,
        "SELECT DISTINCT place_name FROM content.v_public_provenance"
        " WHERE hotel_id = :h AND entity_type = 'nearby_place'",
        h=h,
    ).scalars()
    assert sorted(rows) == ["Far", "Near"]


def test_ac11_only_the_closest_station_requeues_the_summary(db: Connection) -> None:
    h = make_hotel(db, "h", "published")
    first = station(db, h, "Near", distance=1)
    second = station(db, h, "Far", distance=2)
    q(
        db,
        "INSERT INTO content.hotel_summaries (hotel_id, version, status, headline, body_md,"
        " template_version, agent_run_id, created_at)"
        " VALUES (:h, 1, 'published', 'H', 'B', 't', :r, now() - interval '1 hour')",
        h=h,
        r=make_run(db, "summarizer", h),
    )
    q(db, "SET LOCAL session_replication_role = replica")  # now() is fixed: no touch trigger
    q(db, "UPDATE evidence.claims SET updated_at = now() - interval '2 hours'")
    q(db, "SET LOCAL session_replication_role = origin")

    def queued() -> bool:
        sql = "SELECT count(*) FROM pipeline.v_queue_summary WHERE hotel_id = :h"
        return q(db, sql, h=h).scalar_one() == 1

    touch = "UPDATE evidence.claims SET confidence = :c WHERE entity_id = :p"
    q(db, "UPDATE evidence.claims SET status = status")  # no-op
    assert not queued()
    q(db, touch, c=0.91, p=second)
    assert not queued()
    q(db, touch, c=0.91, p=first)
    assert queued()


def test_add_candidate_keeps_one_row_per_station_name(db: Connection) -> None:
    h = make_hotel(db, "h")
    repo = NearbyPlaceRepo(db)
    first = repo.add_candidate(h, PlaceKind.SUBWAY_STATION, "23 St")
    assert repo.add_candidate(h, PlaceKind.SUBWAY_STATION, "23 St") == first
    near = station(db, h, "14 St", distance=1)
    station(db, h, "14 St", distance=2)
    assert repo.add_candidate(h, PlaceKind.SUBWAY_STATION, "14 St") == near
    cafe = repo.add_candidate(h, PlaceKind.RESTAURANT, "C")
    assert repo.add_candidate(h, PlaceKind.RESTAURANT, "C") == cafe


def test_migration_over_populated_rows_keeps_claims_and_verifications(tmp_path: Path) -> None:
    before = tmp_path / "before"
    shutil.copytree(MIGRATIONS_DIR, before)
    for path in before.glob("*.sql"):
        if path.name >= "022":
            path.unlink()
    engine = recreate_database(db_url_for_tests("_test_stations"))
    try:
        init_db(engine, migrations_dir=before)
        with engine.begin() as db:
            h = make_hotel(db, "h", "published")
            pid = q(
                db,
                "INSERT INTO core.nearby_places (hotel_id, kind, name, status, walk_minutes,"
                " lines) VALUES (:h, 'subway_station', 'Old', 'verified', 4, '{A}') RETURNING id",
                h=h,
            ).scalar_one()
            run = make_run(db, "system", h)
            snap = make_snapshot(db, "https://mta.example/old", "mta.example")
            c = make_claim(db, h, run, snap, "walk_minutes", 4, "nearby_place", pid, "accepted")
            verify(db, c, run, make_snapshot(db, "https://osm.example/old", "osm.example"))
        kept = (
            "SELECT (SELECT jsonb_agg(to_jsonb(c)) FROM evidence.claims c),"
            " (SELECT jsonb_agg(to_jsonb(v)) FROM evidence.verifications v)"
        )
        with engine.connect() as db:
            snapshot = q(db, kept).one()
        assert init_db(engine) == ["022_subway_stations"]
        with engine.connect() as db:
            assert q(db, kept).one() == snapshot
            assert closest(db, h) == pid
            assert published_view(db, h) == (
                {"name": "Old", "lines": ["A"], "walk_minutes": 4},
                [{"name": "Old", "lines": ["A"], "walk_minutes": 4}],
            )
    finally:
        engine.dispose()
