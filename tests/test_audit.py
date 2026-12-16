"""Audit trail (spec 12): claim-event trigger, append-only grants, auto-class, KPI views,
backfill, backup/restore. Review-action audit tests live in test_review.py (shared fixtures).
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import db_url_for_tests, recreate_database
from helpers import make_claim, make_hotel, make_run, make_snapshot, q, raises
from sqlalchemy import Connection

from evals.postgres import CONTAINER_VAR
from nychotels.audit import backfill, backup
from nychotels.audit.classify import classify_human_value
from nychotels.audit.context import set_context
from nychotels.domain.audit import AutoClass
from nychotels.domain.fields import FIELDS
from nychotels.domain.models import EntityType
from nychotels.store.db import init_db, make_engine


def _events(db: Connection, claim: uuid.UUID) -> list[Any]:
    return list(
        q(
            db,
            "SELECT old_status::text AS old_status, new_status::text AS new_status,"
            " old_confidence, new_confidence, actor, trace_id, decision_id, scoring_version,"
            " backfilled FROM audit.claim_events WHERE claim_id = :c ORDER BY id",
            c=claim,
        )
    )


def _claim(db: Connection) -> tuple[uuid.UUID, uuid.UUID]:
    hid = make_hotel(db)
    snap = make_snapshot(db, "https://a.com/x", "a.com")
    return hid, make_claim(db, hid, make_run(db, "explorer", hid), snap)


# --------------------------------------------------------------------------- #
# trigger
# --------------------------------------------------------------------------- #
def test_trigger_logs_insert_status_and_confidence_changes_only(db: Connection) -> None:
    _, claim = _claim(db)
    assert [(e.old_status, e.new_status) for e in _events(db, claim)] == [(None, "pending")]

    q(db, "UPDATE evidence.claims SET evidence_excerpt = 'quote' WHERE id = :c", c=claim)
    assert len(_events(db, claim)) == 1  # no-op for status and confidence: no event

    q(db, "UPDATE evidence.claims SET confidence = 0.5 WHERE id = :c", c=claim)
    q(db, "UPDATE evidence.claims SET status = 'verified', confidence = 0.9 WHERE id = :c", c=claim)
    got = _events(db, claim)
    assert [(e.old_status, e.new_status) for e in got] == [
        (None, "pending"),
        ("pending", "pending"),
        ("pending", "verified"),
    ]
    assert float(got[2].old_confidence) == 0.5 and float(got[2].new_confidence) == 0.9
    assert all(e.actor == "system" and e.backfilled is False for e in got)


def test_context_settings_land_in_the_event(db: Connection) -> None:
    _, claim = _claim(db)
    decision = q(
        db,
        "INSERT INTO pipeline.onboarding_decisions (hotel_id, decision, hotel_confidence,"
        " policy_version, decided_by) SELECT hotel_id, 'queued_for_review', 0.5, 'p', 'gate'"
        " FROM evidence.claims WHERE id = :c RETURNING id",
        c=claim,
    ).scalar_one()
    set_context(db, actor="gate", trace_id="ab" * 16, decision_id=decision, scoring_version="s9")
    q(
        db,
        "UPDATE evidence.claims SET status = 'accepted', confidence = 0.95 WHERE id = :c",
        c=claim,
    )
    last = _events(db, claim)[-1]
    assert (last.actor, last.trace_id, last.decision_id, last.scoring_version) == (
        "gate",
        "ab" * 16,
        decision,
        "s9",
    )


# --------------------------------------------------------------------------- #
# append-only
# --------------------------------------------------------------------------- #
def test_pipeline_role_appends_and_reads_but_cannot_change_audit_rows(db: Connection) -> None:
    hid, _ = _claim(db)
    q(db, "SET LOCAL ROLE app_pipeline")
    q(
        db,
        "INSERT INTO audit.review_views (review_queue_id, hotel_id, actor) VALUES (:i, :h, 'kp')",
        i=uuid.uuid4(),
        h=hid,
    )
    assert q(db, "SELECT count(*) FROM audit.claim_events").scalar_one() == 1
    q(db, "SELECT * FROM ops.v_batch_kpis").all()
    for sql in (
        "UPDATE audit.claim_events SET actor = 'x'",
        "DELETE FROM audit.claim_events",
        "UPDATE audit.review_views SET actor = 'x'",
        "DELETE FROM audit.review_events",
    ):
        raises(db, sql, "permission denied")
    q(db, "RESET ROLE")


def test_web_role_gets_nothing_on_audit_or_ops(db: Connection) -> None:
    q(db, "SET LOCAL ROLE app_web")
    raises(db, "SELECT * FROM audit.claim_events", "permission denied")
    raises(db, "SELECT * FROM ops.v_batch_kpis", "permission denied")
    q(db, "RESET ROLE")


def test_owner_role_is_stopped_by_the_append_only_trigger(db: Connection) -> None:
    _claim(db)
    raises(db, "UPDATE audit.claim_events SET actor = 'x'", "append-only")
    raises(db, "DELETE FROM audit.claim_events", "append-only")


# --------------------------------------------------------------------------- #
# auto-class (one case per comparator)
# --------------------------------------------------------------------------- #
H, P = EntityType.HOTEL, EntityType.NEARBY_PLACE


@pytest.mark.parametrize(
    ("entity", "attribute", "human", "agents", "expected"),
    [
        (H, "postal_code", "10036", ["10019"], AutoClass.AGENT_WRONG),  # equality
        (H, "postal_code", "10036", ["10019", "10036"], AutoClass.AGENT_HAD_IT),
        (H, "postal_code", "10036", [], AutoClass.AGENT_MISSING),
        (H, "address_line1", "228 W 47th St", ["228 West 47th Street"], AutoClass.AGENT_HAD_IT),
        (H, "address_line1", "228 W 47th St", ["12 Main Ave"], AutoClass.AGENT_WRONG),
        (
            H,
            "geo",
            {"lat": 40.7593, "lng": -73.9861},
            [{"lat": 40.7594, "lng": -73.9862}],
            AutoClass.AGENT_HAD_IT,
        ),  # within 150 m
        (
            H,
            "geo",
            {"lat": 40.7593, "lng": -73.9861},
            [{"lat": 40.80, "lng": -73.90}],
            AutoClass.AGENT_WRONG,
        ),
        (P, "lines", ["N", "Q"], [["Q", "N"]], AutoClass.AGENT_HAD_IT),  # set
        (P, "lines", ["N", "Q"], [["A"]], AutoClass.AGENT_WRONG),
    ],
)
def test_auto_class_uses_the_field_comparator(
    entity: EntityType, attribute: str, human: Any, agents: list[Any], expected: AutoClass
) -> None:
    assert classify_human_value(FIELDS[(entity, attribute)], human, agents) is expected


# --------------------------------------------------------------------------- #
# ops views
# --------------------------------------------------------------------------- #
def _human_claim(db: Connection, hid: uuid.UUID, attribute: str, value: Any) -> uuid.UUID:
    snap = make_snapshot(db, f"human://kp/{uuid.uuid4()}", "human", "human", 1)
    return q(
        db,
        """INSERT INTO evidence.claims (hotel_id, entity_type, entity_id, attribute, value,
             snapshot_id, asserted_by, evidence_excerpt)
           VALUES (:h, 'hotel', :h, :a, CAST(:v AS jsonb), :s, 'kp', 'value') RETURNING id""",
        h=hid,
        a=attribute,
        v=json.dumps(value),
        s=snap,
    ).scalar_one()


def _hotel_in(db: Connection, slug: str, batch: str, status: str) -> uuid.UUID:
    hid = make_hotel(db, slug, status)
    q(db, "UPDATE core.hotels SET seed_batch = :b WHERE id = :h", b=batch, h=hid)
    return hid


def _event(db: Connection, hid: uuid.UUID, minutes: float | None, **cols: Any) -> None:
    q(
        db,
        """INSERT INTO audit.review_events (review_queue_id, hotel_id, attribute, action,
             human_claim_id, reason_tag, auto_class, rejected_claim_ids, first_viewed_at,
             resolved_at, actor)
           VALUES (gen_random_uuid(), :h, :a, 'correct', :hc, :t, :ac, :rej,
             CASE WHEN CAST(:m AS float) IS NULL THEN NULL
                  ELSE now() - CAST(:m AS float) * interval '1 minute' END, now(), 'kp')""",
        h=hid,
        a=cols.get("attribute", "name"),
        hc=cols.get("human_claim"),
        t=cols.get("tag", "agent_wrong_value"),
        ac=cols.get("auto", "agent_wrong"),
        rej=cols.get("rejected", []),
        m=minutes,
    )


def test_batch_kpis(db: Connection) -> None:
    a1 = _hotel_in(db, "a1", "bA", "published")
    a2 = _hotel_in(db, "a2", "bA", "published")
    a3 = _hotel_in(db, "a3", "bA", "needs_review")
    _hotel_in(db, "b1", "bB", "enriching")  # a batch with nothing published: no division by zero
    h1 = _human_claim(db, a1, "name", "A One")
    _human_claim(db, a1, "postal_code", "10001")
    q(
        db,
        "INSERT INTO pipeline.review_queue (hotel_id, reason) VALUES (:h, 'low_confidence')",
        h=a1,
    )
    q(db, "INSERT INTO pipeline.review_queue (hotel_id, reason) VALUES (:h, 'conflict')", h=a3)
    _event(db, a1, 4.0, human_claim=h1)
    _event(db, a1, 10.0, human_claim=h1)
    _event(db, a3, None)  # no first view: not in the median

    rows = {r.seed_batch: r for r in q(db, "SELECT * FROM ops.v_batch_kpis")}
    a = rows["bA"]
    assert (a.hotels, a.published, a.human_claims) == (3, 2, 2)
    assert float(a.human_claims_per_published) == 1.0
    assert float(a.review_rows_per_hotel) == pytest.approx(0.667, abs=1e-3)
    assert float(a.first_pass_publish_rate) == 0.5  # a2 only (a2 has no human claim)
    assert float(a.median_review_minutes) == pytest.approx(7.0, abs=0.01)
    b = rows["bB"]
    assert (b.hotels, b.published) == (1, 0)
    assert b.human_claims_per_published is None and b.first_pass_publish_rate is None
    assert b.median_review_minutes is None
    assert a2 and a3


def test_field_interventions_and_domain_corrections(db: Connection) -> None:
    hid = _hotel_in(db, "x1", "bA", "needs_review")
    run = make_run(db, "explorer", hid)
    s1 = make_snapshot(db, "https://one.com/p", "one.com")
    s2 = make_snapshot(db, "https://two.com/p", "two.com")
    c1 = make_claim(db, hid, run, s1, "name", "Wrong")
    c2 = make_claim(db, hid, run, s2, "name", "Wrong 2")
    c3 = make_claim(db, hid, run, s1, "postal_code", "10001")
    human = _human_claim(db, hid, "name", "Right")
    _event(db, hid, 1, human_claim=human, rejected=[c1, c2], auto="agent_wrong",
           tag="agent_wrong_value")  # fmt: skip
    _event(db, hid, 1, human_claim=human, rejected=[c1], auto="agent_missing", tag="other")
    _event(db, hid, 1, attribute="postal_code", human_claim=human, rejected=[c3],
           auto="agent_had_it", tag="stale_source")  # fmt: skip

    fields = {r.attribute: r for r in q(db, "SELECT * FROM ops.v_field_interventions")}
    name = fields["name"]
    assert (name.human_claims, name.agent_wrong, name.agent_missing) == (2, 1, 1)
    assert (name.tag_agent_wrong_value, name.tag_other) == (1, 1)
    assert fields["postal_code"].agent_had_it == 1 and fields["postal_code"].tag_stale_source == 1

    domains = {
        r.domain: r.overridden_claims for r in q(db, "SELECT * FROM ops.v_domain_corrections")
    }
    assert domains == {"one.com": 3, "two.com": 1}


# --------------------------------------------------------------------------- #
# backfill
# --------------------------------------------------------------------------- #
@pytest.fixture
def own_engine() -> Any:
    eng = recreate_database(db_url_for_tests("_audit"))
    init_db(eng)
    yield eng
    eng.dispose()


def test_backfill_is_idempotent_and_flags_rows(own_engine: Any) -> None:
    with own_engine.begin() as c:
        hid = make_hotel(c)
        snap = make_snapshot(c, "https://a.com/x", "a.com")
        agent = make_claim(c, hid, make_run(c, "explorer", hid), snap, "postal_code", "10019")
        human = _human_claim(c, hid, "postal_code", "10036")
        q(c, "DELETE FROM audit.claim_events") if False else None
        item = q(
            c,
            "INSERT INTO pipeline.review_queue (hotel_id, reason, detail, status, resolved_by,"
            " resolved_at, resolution_note, corrected_value)"
            " VALUES (:h, 'low_confidence', '{\"attribute\": \"postal_code\"}', 'corrected',"
            " 'kp', now(), 'n', '\"10036\"') RETURNING id",
            h=hid,
        ).scalar_one()
    # the trigger already logged both claims; the backfill covers only what has no event
    with own_engine.begin() as c:
        c.exec_driver_sql("ALTER TABLE audit.claim_events DISABLE TRIGGER claim_events_append_only")
        q(c, "DELETE FROM audit.claim_events")
    first = backfill.backfill(own_engine)
    assert (first.claim_events, first.review_events) == (2, 1)
    assert backfill.backfill(own_engine) == backfill.BackfillReport(claim_events=0, review_events=0)
    with own_engine.connect() as c:
        ev = q(c, "SELECT backfilled, actor, new_status::text FROM audit.claim_events").all()
        assert {tuple(e) for e in ev} == {(True, "backfill", "pending")}
        row = q(
            c,
            "SELECT action, auto_class, human_claim_id, reason_tag, first_viewed_at, backfilled"
            " FROM audit.review_events WHERE review_queue_id = :i",
            i=item,
        ).one()
        assert (row.action, row.auto_class, row.human_claim_id) == ("correct", "agent_wrong", human)
        assert row.reason_tag is None and row.first_viewed_at is None and row.backfilled
    assert agent


# --------------------------------------------------------------------------- #
# backup / restore (pg_dump runs inside the test Postgres)
# --------------------------------------------------------------------------- #
def test_backup_restore_round_trip(tmp_path: Path) -> None:
    url = db_url_for_tests("_backup")
    eng = recreate_database(url)
    init_db(eng)
    snaps = tmp_path / "snapshots"
    (snaps / "01").mkdir(parents=True)
    (snaps / "01" / "a.html").write_text("original")
    with eng.begin() as c:
        make_hotel(c, "keep-me")
    out = backup.backup(
        url.render_as_string(hide_password=False),
        out_dir=tmp_path / "backups",
        snapshot_dir=snaps,
        now=datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC),
        transport=backup.DockerExec(os.environ.get(CONTAINER_VAR)),
    )
    assert out.dump.name == "20261201T120000Z.dump"
    assert out.snapshots.name == "20261201T120000Z.snapshots.tar"
    assert all(size > 0 for size in out.sizes().values())

    with eng.begin() as c:
        make_hotel(c, "added-later")
        q(c, "UPDATE core.hotels SET name = 'Changed' WHERE slug = 'keep-me'")
    (snaps / "01" / "a.html").write_text("tampered")
    (snaps / "02").mkdir()
    (snaps / "02" / "extra.html").write_text("new")
    eng.dispose()  # restore drops objects: no open connections

    backup.restore(
        url.render_as_string(hide_password=False),
        out.dump,
        snapshot_dir=snaps,
        transport=backup.DockerExec(os.environ.get(CONTAINER_VAR)),
    )
    eng2 = make_engine(url.render_as_string(hide_password=False))
    with eng2.connect() as c:
        got = q(c, "SELECT slug, name FROM core.hotels ORDER BY slug").all()
    eng2.dispose()
    assert [tuple(r) for r in got] == [("keep-me", "Test Hotel")]
    assert (snaps / "01" / "a.html").read_text() == "original"
    assert not (snaps / "02").exists()


def test_restore_needs_the_matching_tar(tmp_path: Path) -> None:
    dump = tmp_path / "20260101T000000Z.dump"
    dump.write_bytes(b"x")
    with pytest.raises(backup.BackupError, match="snapshot tar"):
        backup.restore("postgresql+psycopg://u:p@localhost/db", dump, snapshot_dir=tmp_path / "s")
