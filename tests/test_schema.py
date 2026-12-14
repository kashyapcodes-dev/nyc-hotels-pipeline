"""Schema tests against a live database: model/DB drift, DB-enforced invariants, views, grants."""

from __future__ import annotations

import enum

from helpers import (
    make_claim,
    make_hotel,
    make_run,
    make_snapshot,
    make_task,
    q,
    raises,
    verify,
)
from sqlalchemy import Connection, inspect
from sqlalchemy.dialects.postgresql import ENUM

from nychotels.store import models

SCHEMAS = ("core", "evidence", "pipeline", "content", "private", "chat")


# --------------------------------------------------------------------------- #
# Drift
# --------------------------------------------------------------------------- #
def test_models_match_database(db: Connection) -> None:
    insp = inspect(db)
    problems: list[str] = []
    for table in models.Base.metadata.sorted_tables:
        db_cols = {c["name"]: c for c in insp.get_columns(table.name, schema=table.schema)}
        if not db_cols:
            problems.append(f"{table.fullname}: missing in DB")
            continue
        model_cols = {c.name: c for c in table.columns}
        problems += [
            f"{table.fullname}.{n}: in DB, not in model" for n in db_cols.keys() - model_cols.keys()
        ]
        problems += [
            f"{table.fullname}.{n}: in model, not in DB" for n in model_cols.keys() - db_cols.keys()
        ]
        for name in db_cols.keys() & model_cols.keys():
            if db_cols[name]["nullable"] != model_cols[name].nullable:
                problems.append(
                    f"{table.fullname}.{name}: nullable DB={db_cols[name]['nullable']} "
                    f"model={model_cols[name].nullable}"
                )
    db_tables = {(s, t) for s in SCHEMAS for t in insp.get_table_names(schema=s)}
    db_tables |= {("public", t) for t in insp.get_table_names(schema="public")}
    model_tables = {(t.schema, t.name) for t in models.Base.metadata.sorted_tables}
    problems += [f"{s}.{t}: table has no model" for s, t in db_tables - model_tables]
    assert not problems, "\n".join(problems)


def test_mvp_table_and_view_count(db: Connection) -> None:
    insp = inspect(db)
    tables = {f"{s}.{t}" for s in SCHEMAS for t in insp.get_table_names(schema=s)}
    views = {f"{s}.{v}" for s in SCHEMAS for v in insp.get_view_names(schema=s)}
    assert len(tables) == 28, (
        sorted(tables)
    )  # + brands (13), room_types (14), hotel_airport_access (16), observations, review_aspects (18),
    # chat.conversations, messages, message_citations, shortlist_items (19), guardrail_events,
    # rate_limit_windows (20)
    assert views == {
        "pipeline.v_queue_enrichment",
        "pipeline.v_queue_reverify",
        "pipeline.v_queue_verification",
        "pipeline.v_queue_gate",
        "pipeline.v_queue_summary",
        "pipeline.v_queue_room",
        "pipeline.v_queue_places",
        "pipeline.v_queue_aspects",
        "content.v_published_hotels",
        "content.v_public_provenance",
        "content.v_published_room_types",
        "content.v_published_places",
        "content.v_hotel_airport_access",
        "content.v_published_review_aspects",
        "content.v_public_aspect_sources",
        "content.v_chat_search",
    }
    assert q(db, "SELECT count(*) FROM pg_extension WHERE extname = 'vector'").scalar_one() == 0


def test_enums_match_database(db: Connection) -> None:
    seen: dict[str, type[enum.Enum]] = {}
    for table in models.Base.metadata.sorted_tables:
        for col in table.columns:
            if isinstance(col.type, ENUM) and col.type.enum_class is not None:
                seen[f"{col.type.schema}.{col.type.name}"] = col.type.enum_class
    problems = []
    for qualified, py_enum in seen.items():
        schema, name = qualified.split(".")
        labels = (
            q(
                db,
                """SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid
                   JOIN pg_namespace n ON n.oid = t.typnamespace
                   WHERE n.nspname = :s AND t.typname = :n ORDER BY e.enumsortorder""",
                s=schema,
                n=name,
            )
            .scalars()
            .all()
        )
        if labels != [m.value for m in py_enum]:
            problems.append(f"{qualified}: DB={labels} py={[m.value for m in py_enum]}")
    assert not problems, "\n".join(problems)


# --------------------------------------------------------------------------- #
# Invariants
# --------------------------------------------------------------------------- #
def test_verification_must_be_independent(db: Connection) -> None:
    h = make_hotel(db)
    gatherer = make_run(db, "explorer", h)
    system = make_run(db, "system", h)
    verifier = make_run(db, "verifier", h)
    claim = make_claim(
        db, h, gatherer, make_snapshot(db, "https://hotel.example/about", "hotel.example")
    )
    same_domain = make_snapshot(db, "https://hotel.example/rooms", "hotel.example")
    other_domain = make_snapshot(db, "https://ota.example/h/1", "ota.example", "ota", 2)

    ins = """INSERT INTO evidence.verifications
               (claim_id, agent_run_id, evidence_snapshot_id, verdict, evidence_excerpt, confidence, rationale)
             VALUES (:c, :r, :s, 'supports', 'q', 0.85, 'x')"""
    raises(db, ins, "must come from a verifier run", c=claim, r=gatherer, s=other_domain)
    raises(db, ins, "must come from a verifier run", c=claim, r=system, s=other_domain)
    raises(db, ins, "different domain", c=claim, r=verifier, s=same_domain)
    q(db, ins, c=claim, r=verifier, s=other_domain)


def test_system_claims_are_verified_only_by_system(db: Connection) -> None:
    h = make_hotel(db)
    system = make_run(db, "system", h)
    verifier = make_run(db, "verifier", h)
    geosearch = make_snapshot(db, "https://geosearch.example/q", "geosearch.example", "government")
    nominatim = make_snapshot(db, "https://osm.example/q", "osm.example", "map_provider", 2)
    claim = make_claim(db, h, system, geosearch, "geo", {"lat": 40.75, "lng": -73.98})

    ins = """INSERT INTO evidence.verifications
               (claim_id, agent_run_id, evidence_snapshot_id, verdict, evidence_excerpt, confidence, rationale)
             VALUES (:c, :r, :s, 'supports', 'q', 0.92, 'x')"""
    raises(db, ins, "must be verified by a system or places run", c=claim, r=verifier, s=nominatim)
    raises(db, ins, "different domain", c=claim, r=system, s=geosearch)
    q(db, ins, c=claim, r=system, s=nominatim)


def test_system_class_roles_verify_only_each_others_claims(db: Connection) -> None:
    """Spec 15: `system` and `places` runs verify only claims of system-class runs."""
    h = make_hotel(db)
    places = make_run(db, "places", h)
    system = make_run(db, "system", h)
    explorer = make_run(db, "explorer", h)
    verifier = make_run(db, "verifier", h)
    dohmh = make_snapshot(
        db, "https://data.cityofnewyork.us/r.csv", "cityofnewyork.us", "government"
    )
    osm = make_snapshot(db, "https://overpass-api.de/q", "overpass-api.de", "map_provider", 2)
    web = make_snapshot(db, "https://a.example/1", "a.example")
    ins = """INSERT INTO evidence.verifications
               (claim_id, agent_run_id, evidence_snapshot_id, verdict, evidence_excerpt, confidence, rationale)
             VALUES (:c, :r, :s, 'supports', 'q', 0.92, 'x')"""
    place_claim = make_claim(db, h, places, dohmh, "geo", {"lat": 40.75, "lng": -73.98})
    raises(db, ins, "must be verified by a system or places run", c=place_claim, r=verifier, s=osm)
    raises(db, ins, "must be verified by a system or places run", c=place_claim, r=explorer, s=osm)
    raises(db, ins, "different domain", c=place_claim, r=places, s=dohmh)
    q(db, ins, c=place_claim, r=places, s=osm)
    q(db, ins, c=place_claim, r=system, s=osm)
    agent_claim = make_claim(db, h, explorer, web, "name", "Hotel X")
    raises(db, ins, "must come from a verifier run", c=agent_claim, r=places, s=osm)
    raises(db, ins, "must come from a verifier run", c=agent_claim, r=system, s=osm)


def test_claims_only_for_known_fields_and_one_accepted_value(db: Connection) -> None:
    h = make_hotel(db)
    run = make_run(db, "explorer", h)
    snap = make_snapshot(db, "https://a.example/1", "a.example")
    base = """INSERT INTO evidence.claims
                (hotel_id, entity_type, entity_id, attribute, value, snapshot_id, evidence_excerpt {cols})
              VALUES (:h, 'hotel', :h, :a, '"x"', :s, 'q' {vals})"""
    raises(
        db,
        base.format(cols=", agent_run_id", vals=", :r"),
        "foreign key",
        h=h,
        a="star_rating",
        s=snap,
        r=run,
    )
    raises(
        db, base.format(cols="", vals=""), "check constraint", h=h, a="name", s=snap
    )  # no author
    q(
        db, base.format(cols=", asserted_by", vals=", 'reviewer'"), h=h, a="name", s=snap
    )  # human claim
    c1 = make_claim(db, h, run, snap, value="Hotel A")
    c2 = make_claim(db, h, run, snap, value="Hotel B")
    q(db, "UPDATE evidence.claims SET status = 'accepted' WHERE id = :c", c=c1)
    raises(
        db,
        "UPDATE evidence.claims SET status = 'accepted' WHERE id = :c",
        "claims_one_accepted_uq",
        c=c2,
    )


def test_queue_retries_then_escalates_to_human(db: Connection) -> None:
    h = make_hotel(db)
    ins = "INSERT INTO pipeline.tasks (agent_role, hotel_id, idempotency_key) VALUES ('explorer', :h, :k)"
    q(db, ins, h=h, k=f"explorer:{h}")
    raises(db, ins, "tasks_live_idem_uq", h=h, k=f"explorer:{h}")

    outcomes = []
    for _ in range(3):
        q(
            db, "UPDATE pipeline.tasks SET run_after = now() WHERE hotel_id = :h", h=h
        )  # skip backoff
        task_id = q(db, "SELECT id FROM pipeline.claim_next_task('explorer', 'w1')").scalar_one()
        outcomes.append(q(db, "SELECT pipeline.fail_task(:t, 'timeout')", t=task_id).scalar_one())
    assert outcomes == ["queued", "queued", "escalated"]
    assert (
        q(db, "SELECT reason FROM pipeline.review_queue WHERE hotel_id = :h", h=h).scalar_one()
        == "max_retries"
    )
    assert q(db, "SELECT * FROM pipeline.claim_next_task('explorer', 'w1')").one().id is None


def test_onboarding_decisions_are_append_only(db: Connection) -> None:
    h = make_hotel(db)
    q(
        db,
        """INSERT INTO pipeline.onboarding_decisions (hotel_id, decision, hotel_confidence, policy_version, decided_by)
           VALUES (:h, 'published', 0.91, 'pol-1', 'gate')""",
        h=h,
    )
    raises(db, "UPDATE pipeline.onboarding_decisions SET decision = 'rejected'", "append-only")
    raises(db, "DELETE FROM pipeline.onboarding_decisions", "append-only")


def test_statement_citation_is_claim_xor_snapshot(db: Connection) -> None:
    h = make_hotel(db)
    run = make_run(db, "summarizer", h)
    snap = make_snapshot(db, "https://news.example/a", "news.example", "news", 2)
    claim = make_claim(db, h, make_run(db, "explorer", h), snap)
    summary = q(
        db,
        """INSERT INTO content.hotel_summaries (hotel_id, version, template_version, body_md, agent_run_id)
           VALUES (:h, 1, 't1', 'body', :r) RETURNING id""",
        h=h,
        r=run,
    ).scalar_one()
    stmt = q(
        db,
        """INSERT INTO content.summary_statements (summary_id, position, section, text)
           VALUES (:s, 1, 'key_things', 'x') RETURNING id""",
        s=summary,
    ).scalar_one()
    ins = """INSERT INTO content.statement_citations (statement_id, claim_id, snapshot_id, excerpt)
             VALUES (:st, :c, :sn, :e)"""
    raises(db, ins, "check constraint", st=stmt, c=claim, sn=snap, e="q")
    raises(db, ins, "check constraint", st=stmt, c=None, sn=None, e=None)
    raises(db, ins, "check constraint", st=stmt, c=None, sn=snap, e=None)  # editorial needs excerpt
    q(db, ins, st=stmt, c=claim, sn=None, e=None)
    q(db, ins, st=stmt, c=None, sn=snap, e="a quote")


# --------------------------------------------------------------------------- #
# Views
# --------------------------------------------------------------------------- #
def _enrichment(db: Connection, hotel_id: object) -> dict[str, list[str]]:
    rows = q(
        db,
        "SELECT agent_role, missing_attributes FROM pipeline.v_queue_enrichment WHERE hotel_id = :h",
        h=hotel_id,
    )
    return {r.agent_role: r.missing_attributes for r in rows}


DETAILS = [
    "brand",
    "check_in_time",
    "check_out_time",
    "mandatory_fee",
    "pet_fee",
    "pets_allowed",
    "room_count",
]


def test_queue_enrichment_details_waits_for_the_explorer_and_runs_on_published(
    db: Connection,
) -> None:
    """Spec 13: no explorer success -> no details row; a published hotel gets one (optional
    facts); a details task finished within 90 days suppresses it; a live claim fills a field."""
    h = make_hotel(db, status="published")
    assert _enrichment(db, h) == {}  # no explorer success yet
    make_task(db, h, "explorer", "succeeded")
    assert _enrichment(db, h) == {"details": DETAILS}  # explorer/system skip published hotels
    snap = make_snapshot(db, "https://a.example/1", "a.example")
    make_claim(db, h, make_run(db, "details", h), snap, "room_count", 120)
    assert _enrichment(db, h)["details"] == [a for a in DETAILS if a != "room_count"]
    make_task(db, h, "details", "succeeded")
    assert _enrichment(db, h) == {}
    other = make_hotel(db, slug="in-review", status="needs_review")
    make_task(db, other, "explorer", "succeeded")
    assert _enrichment(db, other) == {}


def test_queue_enrichment_explorer_then_system_and_no_loop(db: Connection) -> None:
    h = make_hotel(db, status="discovered")
    assert _enrichment(db, h) == {
        "explorer": ["address_line1", "name", "official_url", "postal_code"]
    }

    make_task(db, h, "explorer", "succeeded")  # found nothing, but finished: no re-queue
    assert _enrichment(db, h) == {"system": ["geo", "neighborhood_id"], "details": DETAILS}

    make_task(db, h, "system", "escalated")
    make_task(db, h, "details", "succeeded")  # optional facts: nothing found ends it too
    assert _enrichment(db, h) == {}

    # a task older than 90 days no longer suppresses the role
    q(
        db,
        "UPDATE pipeline.tasks SET finished_at = now() - interval '91 days' WHERE agent_role = 'system'",
    )
    assert "system" in _enrichment(db, h)


def test_queue_verification_excludes_system_claims(db: Connection) -> None:
    h = make_hotel(db)
    snap = make_snapshot(db, "https://a.example/1", "a.example")
    explorer_claim = make_claim(db, h, make_run(db, "explorer", h), snap)
    make_claim(db, h, make_run(db, "system", h), snap, "neighborhood_id", 1)
    row = q(
        db, "SELECT claim_ids FROM pipeline.v_queue_verification WHERE hotel_id = :h", h=h
    ).one()
    assert row.claim_ids == [explorer_claim]


def _awaiting_verification(db: Connection, hotel_id: object) -> list[object]:
    row = q(
        db,
        "SELECT claim_ids FROM pipeline.v_queue_verification WHERE hotel_id = :h",
        h=hotel_id,
    ).first()
    return [] if row is None else row.claim_ids


def _in_gate(db: Connection, hotel_id: object) -> bool:
    sql = "SELECT 1 FROM pipeline.v_queue_gate WHERE hotel_id = :h"
    return q(db, sql, h=hotel_id).first() is not None


def test_checked_claim_leaves_verification_queue_while_still_pending(db: Connection) -> None:
    h = make_hotel(db)
    make_task(db, h, "explorer", "succeeded")
    make_task(db, h, "system", "succeeded")
    make_task(db, h, "details", "succeeded")
    snap = make_snapshot(db, "https://a.example/1", "a.example")
    claim = make_claim(db, h, make_run(db, "explorer", h), snap)
    assert _awaiting_verification(db, h) == [claim]
    assert not _in_gate(db, h)

    verify(db, claim, make_run(db, "verifier", h), None, "insufficient")
    assert _awaiting_verification(db, h) == []
    assert _in_gate(db, h)  # the gate scores it


def test_escalated_verifier_does_not_loop_and_reaches_gate(db: Connection) -> None:
    h = make_hotel(db)
    make_task(db, h, "explorer", "succeeded")
    make_task(db, h, "system", "succeeded")
    make_task(db, h, "details", "succeeded")
    snap = make_snapshot(db, "https://a.example/1", "a.example")
    explorer = make_run(db, "explorer", h)
    claim = make_claim(db, h, explorer, snap)
    task = make_task(db, h, "verifier", "escalated")
    q(
        db,
        "UPDATE pipeline.tasks SET finished_at = now() + interval '1 minute' WHERE id = :t",
        t=task,
    )
    assert _awaiting_verification(db, h) == []
    assert _in_gate(db, h)

    # a claim created after the escalation is queued again
    later = make_claim(db, h, explorer, snap, "postal_code", "10036")
    q(
        db,
        "UPDATE evidence.claims SET created_at = now() + interval '2 minutes' WHERE id = :c",
        c=later,
    )
    assert _awaiting_verification(db, h) == [later]
    assert claim not in _awaiting_verification(db, h)


def test_human_claims_are_never_queued_for_verification(db: Connection) -> None:
    h = make_hotel(db)
    snap = make_snapshot(db, "https://review.invalid/1", "review.invalid", "human", 1)
    q(
        db,
        """INSERT INTO evidence.claims
             (hotel_id, entity_type, entity_id, attribute, value, snapshot_id, asserted_by,
              evidence_excerpt)
           VALUES (:h, 'hotel', :h, 'name', '"X"', :s, 'reviewer', 'note')""",
        h=h,
        s=snap,
    )
    assert _awaiting_verification(db, h) == []


def test_queue_gate_needs_finished_work_not_verified_claims(db: Connection) -> None:
    h = make_hotel(db)
    snap = make_snapshot(db, "https://a.example/1", "a.example")

    def in_gate() -> bool:
        return (
            q(db, "SELECT 1 FROM pipeline.v_queue_gate WHERE hotel_id = :h", h=h).first()
            is not None
        )

    assert not in_gate()  # no finished task yet
    make_task(db, h, "explorer", "succeeded")
    make_task(db, h, "system", "succeeded")
    make_task(db, h, "details", "succeeded")
    claim = make_claim(db, h, make_run(db, "explorer", h), snap)
    assert not in_gate()  # pending claim
    q(db, "UPDATE evidence.claims SET status = 'insufficient' WHERE id = :c", c=claim)
    assert in_gate()  # nothing verified, still reaches the gate
    q(
        db,
        "INSERT INTO pipeline.tasks (agent_role, hotel_id, idempotency_key) VALUES ('verifier', :h, 'v')",
        h=h,
    )
    assert not in_gate()  # queued task


def test_published_views_only_show_published_hotels_and_no_excerpts(db: Connection) -> None:
    pub = make_hotel(db, "pub", "published")
    hidden = make_hotel(db, "hidden", "needs_review")
    for h in (pub, hidden):
        claim = make_claim(
            db,
            h,
            make_run(db, "explorer", h),
            make_snapshot(db, f"https://{h}.example", f"{h}.example"),
            status="accepted",
        )
        verify(
            db,
            claim,
            make_run(db, "verifier", h),
            make_snapshot(db, f"https://ota/{h}", f"ota-{h}.example", "ota", 2),
        )

    assert q(db, "SELECT id FROM content.v_published_hotels").scalars().all() == [pub]
    rows = q(db, "SELECT * FROM content.v_public_provenance").mappings().all()
    assert {r["hotel_id"] for r in rows} == {pub}
    assert sorted((r["role"], r["verdict"]) for r in rows) == [
        ("explorer", None),
        ("verifier", "supports"),
    ]
    assert not any("excerpt" in col for col in rows[0])
    assert all(r["kind"] == "fact" and not r["confirmed_by_person"] for r in rows)


# --------------------------------------------------------------------------- #
# Grants
# --------------------------------------------------------------------------- #
def test_app_web_reads_only_published_models(db: Connection) -> None:
    q(db, "SET LOCAL ROLE app_web")
    raises(db, "SELECT * FROM evidence.claims", "permission denied")
    raises(db, "SELECT * FROM core.hotels", "permission denied")
    raises(db, "SELECT excerpt FROM content.statement_citations", "permission denied")
    raises(db, "SELECT * FROM core.room_types", "permission denied")  # rooms: the view only
    raises(db, "SELECT * FROM core.nearby_places", "permission denied")  # places: the view only
    raises(db, "SELECT * FROM pipeline.v_queue_places", "permission denied")
    for sql in (
        "SELECT * FROM content.v_published_hotels",
        "SELECT * FROM content.v_published_room_types",
        "SELECT * FROM content.v_published_places",
        "SELECT * FROM content.v_public_provenance",
        "SELECT id, statement_id, claim_id, snapshot_id FROM content.statement_citations",
        "SELECT * FROM content.hotel_summaries",
        "SELECT * FROM core.neighborhoods",
    ):
        q(db, sql)
