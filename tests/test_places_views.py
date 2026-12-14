"""Spec 15 schema: `v_queue_places`, `v_published_places`, `v_public_provenance`, the queue
views that must ignore place claims, and the new columns."""

from __future__ import annotations

import uuid

from helpers import make_claim, make_hotel, make_run, make_snapshot, make_task, q, verify
from sqlalchemy import Connection

PLACE_HOST = ("https://data.cityofnewyork.us/r.csv", "cityofnewyork.us")
OSM_HOST = ("https://overpass-api.de/q", "overpass-api.de")


def published(db: Connection, slug: str = "pub", *, geo: bool = True) -> uuid.UUID:
    h = make_hotel(db, slug, "published")
    if geo:
        run = make_run(db, "system", h)
        snap = make_snapshot(db, f"https://geo.example/{slug}", f"geo-{slug}.example", "government")
        make_claim(db, h, run, snap, "geo", {"lat": 40.75, "lng": -73.98}, status="accepted")
    return h


def place(
    db: Connection,
    hotel: uuid.UUID,
    name: str = "Joe's Pizza",
    kind: str = "restaurant",
    *,
    status: str = "verified",
    walk: str | None = "accepted",
    expires: str = "now() + interval '30 days'",
) -> uuid.UUID:
    pid = q(
        db,
        "INSERT INTO core.nearby_places (hotel_id, kind, name, status, walk_minutes)"
        " VALUES (:h, CAST(:k AS core.place_kind), :n, CAST(:s AS core.entity_status), 3) RETURNING id",
        h=hotel,
        k=kind,
        n=name,
        s=status,
    ).scalar_one()
    if walk:
        run = make_run(db, "places", hotel)
        c = make_claim(
            db, hotel, run, make_snapshot(db, f"{PLACE_HOST[0]}?{pid}", PLACE_HOST[1], "government"),
            "walk_minutes", 3, "nearby_place", pid, walk,
        )  # fmt: skip
        q(db, f"UPDATE evidence.claims SET expires_at = {expires} WHERE id = :c", c=c)
        verify(
            db, c, run, make_snapshot(db, f"{OSM_HOST[0]}?{pid}", OSM_HOST[1], "map_provider", 2)
        )
    return pid


# ----------------------------------------------------------------------------- v_queue_places
def test_queue_lists_published_hotels_with_geo_and_no_recent_places_task(db: Connection) -> None:
    ok = published(db, "ok")
    published(db, "no-geo", geo=False)
    pending = make_hotel(db, "pending", "enriching")
    done = published(db, "done")
    old = published(db, "old")
    escalated = published(db, "escalated")
    make_task(db, done, "places", "succeeded")
    make_task(db, escalated, "places", "escalated")
    make_task(db, old, "places", "succeeded")
    q(
        db,
        "UPDATE pipeline.tasks SET finished_at = now() - interval '91 days' WHERE hotel_id = :h",
        h=old,
    )
    got = set(q(db, "SELECT hotel_id FROM pipeline.v_queue_places").scalars())
    assert got == {ok, old} and pending not in got


def test_geo_must_be_accepted_not_merely_claimed(db: Connection) -> None:
    h = make_hotel(db, "claimed-only", "published")
    run = make_run(db, "system", h)
    snap = make_snapshot(db, "https://geo.example/x", "geo.example", "government")
    make_claim(db, h, run, snap, "geo", {"lat": 40.7, "lng": -73.9}, status="verified")
    assert (
        q(db, "SELECT count(*) FROM pipeline.v_queue_places WHERE hotel_id = :h", h=h).scalar_one()
        == 0
    )


# ----------------------------------------------------------------------------- v_published_places
def test_published_places_hides_everything_that_is_not_verified_and_live(db: Connection) -> None:
    h = published(db)
    good = place(db, h, "Good Pizza")
    place(db, h, "Candidate Pizza", status="candidate")
    place(db, h, "Expired Pizza", expires="now() - interval '1 day'")
    place(db, h, "Unaccepted Pizza", walk="verified")
    place(db, h, "Claimless Pizza", walk=None)
    place(db, h, "Times Sq", "subway_station")
    hidden_hotel = make_hotel(db, "enriching-one", "enriching")
    place(db, hidden_hotel, "Hidden Pizza")
    rows = q(db, "SELECT place_id, name, kind, walk_minutes FROM content.v_published_places").all()
    assert [tuple(r) for r in rows] == [(good, "Good Pizza", "restaurant", 3)]


def test_published_places_exposes_no_excerpt_or_third_party_ids(db: Connection) -> None:
    h = published(db)
    place(db, h)
    cols = list(q(db, "SELECT * FROM content.v_published_places").mappings().one())
    assert cols == [
        "hotel_id", "place_id", "kind", "name", "category_detail", "inspection_grade",
        "inspection_date", "walk_minutes",
    ]  # fmt: skip


# ----------------------------------------------------------------------------- provenance
def test_provenance_lists_place_claims_by_place_without_excerpts(db: Connection) -> None:
    h = published(db)
    place(db, h, "Shown Pizza")
    place(db, h, "Candidate Pizza", status="candidate")  # claims exist, place is not shown
    rows = (
        q(
            db,
            "SELECT * FROM content.v_public_provenance WHERE entity_type = 'nearby_place'",
        )
        .mappings()
        .all()
    )
    assert {(r["place_kind"], r["place_name"]) for r in rows} == {("restaurant", "Shown Pizza")}
    assert sorted((r["role"], str(r["verdict"])) for r in rows) == [
        ("places", "None"),
        ("places", "supports"),
    ]
    assert {r["domain"] for r in rows} == {"cityofnewyork.us", "overpass-api.de"}
    assert not any("excerpt" in col for col in rows[0])
    hotel_rows = (
        q(
            db,
            "SELECT place_kind, place_name FROM content.v_public_provenance WHERE entity_type = 'hotel'",
        )
        .mappings()
        .all()
    )
    assert hotel_rows and all(
        r["place_kind"] is None and r["place_name"] is None for r in hotel_rows
    )


# ----------------------------------------------------------------------------- other queues
def test_place_claims_are_never_offered_to_a_verifier(db: Connection) -> None:
    h = published(db)
    place(db, h, walk=None)
    run = make_run(db, "places", h)
    pid = q(db, "SELECT id FROM core.nearby_places WHERE hotel_id = :h", h=h).scalar_one()
    make_claim(
        db,
        h,
        run,
        make_snapshot(db, "https://x.example/p", "x.example"),
        "walk_minutes",
        3,
        "nearby_place",
        pid,
    )
    assert (
        q(
            db, "SELECT count(*) FROM pipeline.v_queue_verification WHERE hotel_id = :h", h=h
        ).scalar_one()
        == 0
    )
    agent = make_run(db, "explorer", h)
    make_claim(db, h, agent, make_snapshot(db, "https://y.example/p", "y.example"), "name", "Hotel")
    assert (
        q(
            db, "SELECT count(*) FROM pipeline.v_queue_verification WHERE hotel_id = :h", h=h
        ).scalar_one()
        == 1
    )


def test_only_the_station_re_triggers_the_summary(db: Connection) -> None:
    h = published(db)
    q(
        db,
        "INSERT INTO content.hotel_summaries (hotel_id, version, status, headline, body_md,"
        " template_version, agent_run_id) VALUES (:h, 1, 'published', 'H', 'B', 't', :r)",
        h=h,
        r=make_run(db, "summarizer", h),
    )
    q(
        db,
        "UPDATE content.hotel_summaries SET created_at = now() - interval '1 hour' WHERE hotel_id = :h",
        h=h,
    )
    q(db, "SET LOCAL session_replication_role = replica")  # now() is fixed: no touch trigger
    q(
        db,
        "UPDATE evidence.claims SET updated_at = now() - interval '2 hours' WHERE hotel_id = :h",
        h=h,
    )
    q(db, "SET LOCAL session_replication_role = origin")
    assert (
        q(db, "SELECT count(*) FROM pipeline.v_queue_summary WHERE hotel_id = :h", h=h).scalar_one()
        == 0
    )
    place(db, h, "Fresh Pizza")  # a new accepted food claim: not a summary fact
    assert (
        q(db, "SELECT count(*) FROM pipeline.v_queue_summary WHERE hotel_id = :h", h=h).scalar_one()
        == 0
    )
    place(db, h, "Times Sq", "subway_station")  # a station claim is
    assert (
        q(db, "SELECT count(*) FROM pipeline.v_queue_summary WHERE hotel_id = :h", h=h).scalar_one()
        == 1
    )


def test_reverify_carries_the_place_kind_and_waits_for_a_live_places_task(db: Connection) -> None:
    h = published(db)
    pid = place(db, h, expires="now() + interval '2 days'")
    q(db, "SELECT set_config('nychotels.refresh_window_days', '14', true)")
    row = q(
        db,
        "SELECT place_kind, owner_role::text, attribute FROM pipeline.v_queue_reverify WHERE entity_id = :p",
        p=pid,
    ).one()
    assert tuple(row) == ("restaurant", "system", "walk_minutes")  # walk_minutes is owned by system
    make_task(db, h, "places", "queued")
    assert (
        q(
            db, "SELECT count(*) FROM pipeline.v_queue_reverify WHERE entity_id = :p", p=pid
        ).scalar_one()
        == 0
    )


def test_new_columns_and_policies(db: Connection) -> None:
    pol = q(
        db,
        "SELECT attribute, owner_role::text, required, min_sources, confidence_threshold::float,"
        " ttl_days, authority_of_record FROM evidence.field_policies WHERE entity_type = 'nearby_place'"
        " ORDER BY attribute",
    ).all()
    assert [tuple(r) for r in pol] == [
        ("category_detail", "places", False, 1, 0.85, 90, True),
        ("inspection_grade", "places", False, 1, 0.85, 90, True),
        ("lines", "system", True, 2, 0.9, 90, False),
        ("walk_minutes", "system", True, 2, 0.8, 90, False),
    ]
    h = published(db)
    raises_ok = q(
        db,
        "INSERT INTO core.nearby_places (hotel_id, kind, name, inspection_grade) VALUES (:h, 'restaurant', 'x', 'A') RETURNING id",
        h=h,
    ).scalar_one()
    assert raises_ok
