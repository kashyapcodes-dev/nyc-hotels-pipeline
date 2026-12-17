"""Spec 3: the facts read per hotel and every definition the overview is built from."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from helpers import make_claim, make_hotel, make_run, make_snapshot, q, verify
from sqlalchemy import Connection

from nychotels.domain.models import ClaimStatus, EntityType, HotelStatus, ReviewReason
from nychotels.review_ui.inventory import (
    Filter,
    Overview,
    Stage,
    State,
    best_state,
    matching,
    overview,
    stage,
)
from nychotels.store.inventory_repo import (
    HotelFacts,
    read_hotels,
    read_policies,
    read_unassigned_cost,
)


@pytest.fixture
def conn(db: Connection) -> Connection:
    q(db, "DELETE FROM core.hotels")  # rolled back with the test
    q(db, "UPDATE pipeline.agent_runs SET cost_usd = 0")
    return db


def hotel(
    conn: Connection, slug: str, batch: str | None = None, status: str = "enriching"
) -> uuid.UUID:
    hid = make_hotel(conn, slug, status)
    q(
        conn,
        "UPDATE core.hotels SET seed_batch = :b, name = :n WHERE id = :i",
        b=batch,
        n=slug,
        i=hid,
    )
    return hid


class World:
    """Claims from one explorer run and one page."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn
        self.run = make_run(conn, "explorer")
        self.snap = make_snapshot(conn, "https://inv.example/1", "inv.example")

    def claim(
        self,
        hid: uuid.UUID,
        attribute: str = "name",
        status: str = "pending",
        entity_type: str = "hotel",
        entity_id: uuid.UUID | None = None,
    ) -> uuid.UUID:
        return make_claim(
            self.conn,
            hid,
            self.run,
            self.snap,
            attribute,
            entity_type=entity_type,
            entity_id=entity_id,
            status=status,
        )

    def room(self, hid: uuid.UUID, name: str, status: str = "candidate") -> uuid.UUID:
        return q(
            self.conn,
            "INSERT INTO core.room_types (hotel_id, name, status) VALUES (:h, :n, :s) RETURNING id",
            h=hid,
            n=name,
            s=status,
        ).scalar_one()

    def decide(self, hid: uuid.UUID) -> None:
        q(
            self.conn,
            "INSERT INTO pipeline.onboarding_decisions"
            " (hotel_id, decision, hotel_confidence, policy_version, decided_by)"
            " VALUES (:h, 'queued_for_review', 0.5, 'p', 'gate')",
            h=hid,
        )


def facts_of(conn: Connection, hid: uuid.UUID) -> HotelFacts:
    return next(f for f in read_hotels(conn) if f.id == hid)


def build(conn: Connection, batch: str | None = None) -> Overview:
    return overview(
        read_hotels(conn), read_policies(conn), batch, unassigned_cost=read_unassigned_cost(conn)
    )


def seed_mixed(conn: Connection) -> dict[str, uuid.UUID]:
    """One hotel per funnel stage over two batches and none."""
    w = World(conn)
    ids = {
        "loaded": hotel(conn, "loaded", "b1", "discovered"),
        "claims": hotel(conn, "claims", "b1"),
        "verified": hotel(conn, "verified", "b2", "verifying"),
        "decided": hotel(conn, "decided", "b2", "needs_review"),
        "full": hotel(conn, "full", "b1", "published"),
        "bare": hotel(conn, "bare", None, "published"),
    }
    w.claim(ids["claims"])
    claim = w.claim(ids["verified"], status="verified")
    other = make_snapshot(conn, "https://other.example/1", "other.example")
    verify(conn, claim, make_run(conn, "verifier"), other)
    w.decide(ids["decided"])
    w.claim(ids["full"], "name", "accepted")
    w.claim(ids["full"], "address_line1", "accepted")
    w.room(ids["full"], "King")
    q(
        conn,
        "INSERT INTO core.nearby_places (hotel_id, kind, name) VALUES (:h, 'cafe', 'C')",
        h=ids["full"],
    )
    run = make_run(conn, "summarizer", ids["full"])
    q(conn, "UPDATE pipeline.agent_runs SET cost_usd = 3 WHERE id = :i", i=run)
    q(
        conn,
        "INSERT INTO content.hotel_summaries"
        " (hotel_id, version, status, template_version, body_md, agent_run_id)"
        " VALUES (:h, 1, 'published', 't', 'b', :r)",
        h=ids["full"],
        r=run,
    )
    q(
        conn,
        "INSERT INTO content.review_aspects"
        " (hotel_id, theme, positive, negative, neutral, sources, contested)"
        " SELECT :h, enum_first(NULL::content.review_theme), 2, 0, 0, 2, false",
        h=ids["full"],
    )
    for _ in range(2):
        q(
            conn,
            "INSERT INTO pipeline.review_queue (hotel_id, reason) VALUES (:h, 'conflict')",
            h=ids["decided"],
        )
    q(  # tied to a claim only: no hotel, so not counted (as in the review queue)
        conn,
        "INSERT INTO pipeline.review_queue (claim_id, reason)"
        " SELECT id, 'conflict' FROM evidence.claims LIMIT 1",
    )
    loose = make_run(conn, "retro")
    q(conn, "UPDATE pipeline.agent_runs SET cost_usd = 1 WHERE id = :i", i=loose)
    return ids


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        (list(ClaimStatus), State.ACCEPTED),
        (["pending", "verified", "conflicted"], State.VERIFIED),
        (["pending", "insufficient", "conflicted"], State.CONFLICTED),
        (["pending", "insufficient"], State.INSUFFICIENT),
        (["pending", "rejected"], State.PENDING),
        (["rejected", "superseded"], State.NONE),
        ([], State.NONE),
    ],
)
def test_ac4_best_state_precedence(statuses: list[Any], expected: State) -> None:
    assert best_state(ClaimStatus(s) for s in statuses) is expected


def test_read_hotels_facts(conn: Connection) -> None:
    ids = seed_mixed(conn)
    full = facts_of(conn, ids["full"])
    assert (full.name, full.batch, full.status) == ("full", "b1", HotelStatus.PUBLISHED)
    assert full.claims[EntityType.HOTEL, full.id, "name"] == {ClaimStatus.ACCEPTED}
    assert full.claims[EntityType.HOTEL, full.id, "geo"] == frozenset()
    assert full.ever_claimed and not full.verified and not full.decided
    assert len(full.rooms) == len(full.places) == 1
    assert full.has_summary and full.has_aspects
    assert full.cost_usd == Decimal(3)
    assert facts_of(conn, ids["decided"]).open_reviews == {ReviewReason.CONFLICT: 2}


def test_read_hotels_last_updated_and_expired(conn: Connection) -> None:
    hid = hotel(conn, "h")
    cid = World(conn).claim(hid, status="accepted")
    q(
        conn,
        "UPDATE evidence.claims SET expires_at = now() - interval '1 day' WHERE id = :c",
        c=cid,
    )
    before = facts_of(conn, hid)
    assert before.expired_accepted == 1
    # the touch trigger owns updated_at on update, so date the hotel at insert
    q(
        conn,
        "INSERT INTO core.hotels (slug, dedupe_key, name, updated_at)"
        " VALUES ('old', 'old', 'old', '2020-01-01Z')",
    )
    old = q(conn, "SELECT id FROM core.hotels WHERE slug = 'old'").scalar_one()
    assert facts_of(conn, old).updated_at.year == 2020
    q(
        conn,
        "INSERT INTO evidence.claims (hotel_id, entity_type, entity_id, attribute, value,"
        " snapshot_id, asserted_by, evidence_excerpt)"
        " SELECT :h, 'hotel', :h, 'name', '\"x\"', snapshot_id, 'kp', 'q'"
        " FROM evidence.claims WHERE id = :c",
        h=old,
        c=cid,
    )
    assert facts_of(conn, old).updated_at == before.updated_at


def test_ac2_funnel_never_grows(conn: Connection) -> None:
    ids = seed_mixed(conn)
    assert [stage(facts_of(conn, ids[s])) for s in ("loaded", "claims", "verified")] == [
        Stage.LOADED,
        Stage.CLAIMS,
        Stage.VERIFIED,
    ]
    funnel = build(conn).funnel
    assert [r.stage for r in funnel] == list(Stage)
    assert [r.count.n for r in funnel] == [6, 5, 4, 3, 2]
    assert [r.drop for r in funnel] == [None, 1, 1, 1, 1]
    assert funnel[0].pct == 100 and funnel[-1].pct == pytest.approx(100 / 3)


def test_ac3_ac4_rows_and_statuses_sum_to_total(conn: Connection) -> None:
    seed_mixed(conn)
    o = build(conn)
    assert o.total.n == 6
    assert sum(c.n for c in o.statuses.values()) == 6
    assert list(o.statuses) == list(HotelStatus)
    assert {r.attribute for r in o.hotel_table} >= {"name", "geo", "postal_code"}
    assert all(sum(c.n for c in r.cells.values()) == 6 for r in o.hotel_table)
    rows = {r.attribute: r for r in o.hotel_table}
    assert rows["name"].required and not rows["postal_code"].required
    assert rows["name"].cells[State.ACCEPTED].n == 1
    assert rows["name"].cells[State.VERIFIED].n == 1


def test_ac4_only_retired_claims_are_none_but_count_as_claims(conn: Connection) -> None:
    hid = hotel(conn, "h")
    World(conn).claim(hid, status="superseded")
    o = build(conn)
    name = next(r for r in o.hotel_table if r.attribute == "name")
    assert name.cells[State.NONE].n == 1
    assert [r.count.n for r in o.funnel] == [1, 1, 0, 0, 0]


def test_ac5_room_and_place_tables_skip_rejected(conn: Connection) -> None:
    w = World(conn)
    hid = hotel(conn, "h")
    hotel(conn, "none")
    king = w.room(hid, "King")
    queen = w.room(hid, "Queen", "verified")
    gone = w.room(hid, "Gone", "rejected")
    w.claim(hid, "sq_ft", "accepted", "room_type", king)
    w.claim(hid, "sq_ft", "accepted", "room_type", gone)
    w.claim(hid, "sq_ft", "pending", "room_type", queen)
    o = build(conn)
    assert (o.room_table.total, o.room_table.hotels) == (2, 1)
    sq_ft = next(r for r in o.room_table.rows if r.attribute == "sq_ft")
    assert (sq_ft.cells[State.ACCEPTED], sq_ft.cells[State.PENDING]) == (1, 1)
    assert sum(sq_ft.cells.values()) == 2
    assert (o.place_table.total, o.place_table.hotels) == (0, 0)
    assert {r.attribute for r in o.place_table.rows} >= {"walk_minutes", "lines"}


def test_overview_headlines(conn: Connection) -> None:
    seed_mixed(conn)
    o = build(conn)
    assert (o.published.n, o.published_pct) == (2, pytest.approx(100 / 3))
    assert o.needs_review.n == 1
    assert o.open_reviews == 2  # the item without a hotel is not counted
    assert o.reviews_by_reason == {ReviewReason.CONFLICT: 2}
    assert o.avg_accepted == 1.0  # 2 accepted over 2 published hotels
    assert o.hotel_attributes == len(o.hotel_table)
    assert (o.no_rooms.n, o.no_places.n, o.no_summary.n) == (1, 1, 1)
    assert (o.summaries, o.aspects, o.expired_accepted) == (1, 1, 0)
    assert (o.total_cost, o.unassigned_cost) == (Decimal(4), Decimal(1))
    assert o.cost_per_published == Decimal(2)


def test_ac7_batch_scopes_every_number(conn: Connection) -> None:
    seed_mixed(conn)
    o = build(conn, "b1")
    assert o.batches == ["b1", "b2"]
    assert o.total.n == 3 and o.total.filter == Filter(batch="b1")
    assert [r.count.n for r in o.funnel] == [3, 2, 1, 1, 1]
    assert all(sum(c.n for c in r.cells.values()) == 3 for r in o.hotel_table)
    assert (o.open_reviews, o.summaries, o.room_table.total) == (0, 1, 1)
    assert (o.total_cost, o.unassigned_cost) == (Decimal(3), Decimal(0))
    assert build(conn, "_none").total.n == 1
    assert build(conn, "").total.n == 6
    assert build(conn, "nope").total.n == 0


def test_every_hotel_count_matches_its_filter(conn: Connection) -> None:
    seed_mixed(conn)
    facts = read_hotels(conn)
    for batch in (None, "b1", "b2", "_none"):
        o = build(conn, batch)
        counts = [o.total, o.published, o.needs_review, o.no_rooms, o.no_places, o.no_summary]
        counts += [r.count for r in o.funnel] + list(o.statuses.values())
        counts += [c for r in o.hotel_table for c in r.cells.values()]
        for c in counts:
            assert len(matching(facts, c.filter)) == c.n, c.filter
            assert c.filter.batch == batch


def test_matching(conn: Connection) -> None:
    ids = seed_mixed(conn)
    facts = read_hotels(conn)

    def names(**kw: str) -> set[str]:
        return {f.name for f in matching(facts, Filter(**kw))}

    assert names() == names(batch="", status="", q="", cohort="") == set(ids)
    assert names(q="ULL") == {"full"}
    assert names(batch="b1", status="published") == {"full"}
    assert names(attr="name", state="accepted") == {"full"}
    assert names(attr="name") == names(state="accepted") == set(ids)  # only together
    assert names(cohort="decided") == {"decided", "full", "bare"}
    assert names(cohort="no_rooms") == {"bare"}  # published only
    for bad in (
        {"batch": "zz"},
        {"status": "zz"},
        {"cohort": "zz"},
        {"attr": "zz", "state": "none"},
        {"attr": "name", "state": "zz"},
    ):
        assert names(**bad) == set(), bad


def test_ac9_empty_database(conn: Connection) -> None:
    q(conn, "UPDATE pipeline.agent_runs SET cost_usd = 0")
    o = build(conn)
    assert o.total.n == 0 and o.published_pct is None
    assert o.avg_accepted is None and o.cost_per_published is None
    assert all(r.count.n == 0 and r.pct is None for r in o.funnel)
    assert o.hotel_table and o.room_table.rows and o.place_table.rows
    assert o.batches == [] and o.reviews_by_reason == {}
