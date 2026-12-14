"""Spec 18 database side: grants, public views, the aspects queue and TTL, the `review` role
next to summary suppression, and the observation-driven summary re-trigger."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from aspects_fakes import no_text
from helpers import make_claim, make_hotel, make_run, make_snapshot, q, raises
from sqlalchemy import Connection

from nychotels.domain.aspects import AspectObservation, aggregate
from nychotels.domain.models import Stance, Theme
from nychotels.settings import load_settings
from nychotels.store.pipeline_repo import QueueRepo, QueueView
from nychotels.store.summary_repo import NewStatement, NewSummary, SummaryRepo

PARA = "PRIVATE-PARAPHRASE-XYZ"
QUOTE = "PRIVATE-QUOTE-SENTENCE-XYZ here"


def snap(db: Connection, domain: str, url: str | None = None) -> int:
    return make_snapshot(db, url or f"https://{domain}/p", domain, "news", 2)


def observe(
    db: Connection,
    hid: uuid.UUID,
    snap_id: int,
    theme: str = "service",
    stance: str = "positive",
    quote: str = QUOTE,
    run: uuid.UUID | None = None,
) -> None:
    q(
        db,
        "INSERT INTO private.observations (hotel_id, theme, stance, snapshot_id, paraphrase,"
        " evidence_quote, agent_run_id) VALUES (:h, CAST(:t AS content.review_theme),"
        " CAST(:s AS private.observation_stance), :sn, :p, :q, :r)",
        h=hid,
        t=theme,
        s=stance,
        sn=snap_id,
        p=PARA,
        q=quote,
        r=run or make_run(db, "review", hid),
    )


def aspect_row(db: Connection, hid: uuid.UUID, theme: str = "service", sources: int = 2) -> None:
    q(
        db,
        "INSERT INTO content.review_aspects (hotel_id, theme, positive, negative, neutral,"
        " sources, contested) VALUES (:h, CAST(:t AS content.review_theme), :n, 0, 0, :n, false)",
        h=hid,
        t=theme,
        n=sources,
    )


# ------------------------------------------------------------------ grants
def test_app_web_cannot_read_private_or_the_aspects_table(db: Connection) -> None:
    q(db, "SET LOCAL ROLE app_web")
    raises(db, "SELECT * FROM private.observations", "permission denied")
    raises(db, "SELECT paraphrase FROM private.observations", "permission denied")
    raises(db, "SELECT * FROM content.review_aspects", "permission denied")
    raises(db, "SELECT * FROM pipeline.v_queue_aspects", "permission denied")


def test_app_web_has_no_usage_on_the_private_schema(db: Connection) -> None:
    assert not q(db, "SELECT has_schema_privilege('app_web', 'private', 'USAGE')").scalar_one()
    assert q(db, "SELECT has_schema_privilege('app_pipeline', 'private', 'USAGE')").scalar_one()
    assert not q(
        db, "SELECT has_table_privilege('app_web', 'private.observations', 'SELECT')"
    ).scalar_one()


def test_app_web_reads_the_two_views_and_they_expose_no_text(db: Connection) -> None:
    hid = make_hotel(db, "g", "published")
    observe(db, hid, snap(db, "a.example"))
    observe(db, hid, snap(db, "b.example"))
    aspect_row(db, hid)
    q(db, "SET LOCAL ROLE app_web")
    counts = q(db, "SELECT * FROM content.v_published_review_aspects")
    pages = q(db, "SELECT * FROM content.v_public_aspect_sources")
    assert counts.rowcount == 1 and pages.rowcount == 2
    cols = {*counts.keys(), *pages.keys()}
    assert not {c for c in cols if "quote" in c or "paraphrase" in c or "excerpt" in c}
    assert PARA not in repr(q(db, "SELECT * FROM content.v_public_aspect_sources").all())


def test_unpublished_hotels_are_absent_from_both_views(db: Connection) -> None:
    hid = make_hotel(db, "draft", "verifying")
    observe(db, hid, snap(db, "a.example"))
    aspect_row(db, hid)
    q(db, "SET LOCAL ROLE app_web")
    assert q(db, "SELECT * FROM content.v_published_review_aspects").rowcount == 0
    assert q(db, "SELECT * FROM content.v_public_aspect_sources").rowcount == 0


def test_the_sources_view_lists_only_themes_with_a_row_and_in_window(db: Connection) -> None:
    hid = make_hotel(db, "w", "published")
    observe(db, hid, snap(db, "a.example"), "service")
    observe(db, hid, snap(db, "b.example"), "service")
    observe(db, hid, snap(db, "c.example"), "rooms")  # no aspect row: hidden theme
    old = snap(db, "old.example")
    observe(db, hid, old, "service")
    q(
        db,
        "UPDATE private.observations SET observed_at = now() - interval '731 days' WHERE snapshot_id = :s",
        s=old,
    )
    aspect_row(db, hid)
    rows = q(db, "SELECT theme, domain FROM content.v_public_aspect_sources").all()
    assert sorted(tuple(r) for r in rows) == [("service", "a.example"), ("service", "b.example")]


def test_the_window_setting_applies_to_the_sources_view(db: Connection) -> None:
    hid = make_hotel(db, "ws", "published")
    a, b = snap(db, "a.example"), snap(db, "b.example")
    observe(db, hid, a)
    observe(db, hid, b)
    q(
        db,
        "UPDATE private.observations SET observed_at = now() - interval '40 days' WHERE snapshot_id = :s",
        s=a,
    )
    aspect_row(db, hid)
    assert q(db, "SELECT count(*) FROM content.v_public_aspect_sources").scalar_one() == 2
    q(db, "SELECT set_config('nychotels.review_window_days', '30', true)")
    assert q(db, "SELECT count(*) FROM content.v_public_aspect_sources").scalar_one() == 1


# ------------------------------------------------------------------ own domain: SQL equals Python
@pytest.mark.parametrize(
    ("official", "brand_domains", "own"),
    [
        ("https://www.own.example/stay", [], {"own.example"}),
        ("https://rooms.own.example/", [], {"own.example"}),
        (None, ["brandsite.example"], {"brandsite.example"}),
        ("https://other.example/", [], {"other.example"}),
    ],
)
def test_sql_and_python_agree_on_own_domains(
    db: Connection, official: str | None, brand_domains: list[str], own: set[str]
) -> None:
    from nychotels.store.observation_repo import ObservationRepo

    hid = make_hotel(db, "own", "published")
    q(db, "UPDATE core.hotels SET official_url = :u WHERE id = :h", u=official, h=hid)
    if brand_domains:
        bid = q(
            db,
            "INSERT INTO core.brands (name, official_domains) VALUES ('Bx', CAST(:d AS text[]))"
            " RETURNING id",
            d=brand_domains,
        ).scalar_one()
        q(db, "UPDATE core.hotels SET brand_id = :b WHERE id = :h", b=bid, h=hid)
    domains = ["own.example", "brandsite.example", "other.example"]
    for d in domains:
        observe(db, hid, snap(db, d))
    aspect_row(db, hid)
    repo = ObservationRepo(db, no_text)
    python_own = repo.own_domains(hid)
    counted_py = {
        d
        for d in domains
        if d not in python_own and not any(d.endswith("." + o) for o in python_own)
    }
    in_sql = {r[0] for r in q(db, "SELECT domain FROM content.v_public_aspect_sources")}
    assert in_sql == counted_py
    assert python_own == own


def test_python_aggregation_excludes_the_registrable_domain_only() -> None:
    now = datetime(2026, 12, 2, tzinfo=UTC)
    obs = [
        AspectObservation(
            domain=d,
            tier=2,
            theme=Theme.SERVICE,
            stance=Stance.POSITIVE,
            evidence_quote=f"{d} remark",
            observed_at=now,
        )
        for d in ("own.example", "a.example", "b.example")
    ]
    got = aggregate(obs, now=now, min_words=12, window_days=730, own_domains={"own.example"})
    assert got[0].sources == 2


# ------------------------------------------------------------------ queue and TTL
def review_run(db: Connection, hid: uuid.UUID, days_ago: int, status: str = "succeeded") -> None:
    run = make_run(db, "review", hid)
    q(
        db,
        "UPDATE pipeline.agent_runs SET status = CAST(:s AS pipeline.run_status),"
        " started_at = now() - make_interval(days => :d) WHERE id = :r",
        s=status,
        d=days_ago,
        r=run,
    )


def test_the_aspects_queue_lists_published_hotels_only(db: Connection) -> None:
    pub = make_hotel(db, "pub", "published")
    draft = make_hotel(db, "draft", "enriching")
    ids = {r[0] for r in q(db, "SELECT hotel_id FROM pipeline.v_queue_aspects")}
    assert pub in ids and draft not in ids


def test_a_failed_run_does_not_count_and_a_succeeded_one_does(db: Connection) -> None:
    hid = make_hotel(db, "r", "published")
    review_run(db, hid, 1, "failed")
    assert (
        q(
            db, "SELECT last_run_at FROM pipeline.v_queue_aspects WHERE hotel_id = :h", h=hid
        ).scalar_one()
        is None
    )
    review_run(db, hid, 3, "succeeded")
    assert q(
        db,
        "SELECT last_run_at IS NOT NULL FROM pipeline.v_queue_aspects WHERE hotel_id = :h",
        h=hid,
    ).scalar_one()


def test_the_run_ttl_selects_never_run_and_181_days_and_skips_179(db: Connection) -> None:
    never = make_hotel(db, "never", "published")
    old = make_hotel(db, "old", "published")
    fresh = make_hotel(db, "fresh", "published")
    review_run(db, old, 181)
    review_run(db, fresh, 179)
    ttl = load_settings().reviews.ttl_days
    due = set(QueueRepo(db).hotels(QueueView.ASPECTS, days=ttl))
    assert never in due and old in due and fresh not in due


def test_the_refresh_lead_selects_167_days_and_skips_165(db: Connection) -> None:
    a, b = make_hotel(db, "a167", "published"), make_hotel(db, "b165", "published")
    review_run(db, a, 167)
    review_run(db, b, 165)
    s = load_settings()
    lead = max(1, s.reviews.ttl_days - s.refresh.window_days)
    assert lead == 166
    due = set(QueueRepo(db).hotels(QueueView.ASPECTS, days=lead))
    assert a in due and b not in due


# ------------------------------------------------------------------ role and suppression
def publish_summary(
    db: Connection, hid: uuid.UUID, section: str = "service", cited: str = "name", hours: int = 1
) -> None:
    """A published summary created `hours` from now (a transaction's `now()` never moves, so a
    "newer input" is made by dating the summary or the input explicitly)."""
    run = make_run(db, "summarizer", hid)
    claim = make_claim(
        db,
        hid,
        make_run(db, "details", hid),
        snap(db, f"{cited}.example"),
        cited,
        "x",
        status="accepted",
    )
    SummaryRepo(db).publish(
        NewSummary(
            hotel_id=hid,
            template_version="t1",
            grounding_score=1.0,
            agent_run_id=run,
            statements=[
                NewStatement(
                    section=section,
                    text="Staff help.",
                    claim_ids=[],
                    editorial=[(snap(db, "e.example"), "an excerpt")],
                ),
                NewStatement(section="facts", text="A fact.", claim_ids=[claim], editorial=[]),
            ],
        )
    )
    q(
        db,
        "UPDATE content.hotel_summaries SET created_at = now() + make_interval(hours => :n)"
        " WHERE hotel_id = :h",
        n=hours,
        h=hid,
    )


def later(db: Connection, hid: uuid.UUID, hours: int = 2) -> None:
    q(
        db,
        "UPDATE private.observations SET observed_at = now() + make_interval(hours => :n)"
        " WHERE hotel_id = :h",
        n=hours,
        h=hid,
    )


def queued(db: Connection, hid: uuid.UUID) -> bool:
    return hid in QueueRepo(db).hotels(QueueView.SUMMARY)


def test_a_review_run_never_suppresses_the_summary_queue(db: Connection) -> None:
    hid = make_hotel(db, "nosum", "published")
    assert queued(db, hid)
    review_run(db, hid, 0, "succeeded")
    assert queued(db, hid)  # only a `summarizer` run suppresses


def test_a_used_theme_requeues_and_an_unused_theme_does_not(db: Connection) -> None:
    hid = make_hotel(db, "used", "published")
    publish_summary(db, hid, "service")
    assert not queued(db, hid)
    observe(db, hid, snap(db, "a.example"), "rooms")
    later(db, hid)
    assert not queued(db, hid)  # rooms is not in the published summary
    observe(db, hid, snap(db, "b.example"), "service")
    later(db, hid)
    assert queued(db, hid)


def test_a_hotel_without_a_summary_requeues_on_any_new_observation(db: Connection) -> None:
    hid = make_hotel(db, "none", "published")
    assert queued(db, hid)  # never summarized: always queued
    make_run(db, "summarizer", hid)
    q(
        db,
        "UPDATE pipeline.agent_runs SET status = 'succeeded', started_at = now() + interval '1 hour' WHERE hotel_id = :h",
        h=hid,
    )
    assert not queued(db, hid)  # a succeeded run that produced nothing suppresses it
    observe(db, hid, snap(db, "a.example"), "dining")  # any theme counts without a summary
    later(db, hid, 2)
    assert queued(db, hid)


def test_observations_aging_out_and_recomputation_do_not_requeue(db: Connection) -> None:
    hid = make_hotel(db, "age", "published")
    publish_summary(db, hid)
    observe(db, hid, snap(db, "a.example"), "service")
    q(
        db,
        "UPDATE private.observations SET observed_at = now() - interval '731 days' WHERE hotel_id = :h",
        h=hid,
    )
    assert not queued(db, hid)  # out of the window
    aspect_row(db, hid)
    q(
        db,
        "UPDATE content.review_aspects SET computed_at = now() + interval '3 hours' WHERE hotel_id = :h",
        h=hid,
    )
    assert not queued(db, hid)  # aspects are display only


def test_the_accepted_claim_rule_still_works_and_other_claims_do_not_requeue(
    db: Connection,
) -> None:
    hid = make_hotel(db, "claims", "published")
    publish_summary(db, hid, cited="room_count", hours=1)
    assert not queued(db, hid)
    for attribute in ("mandatory_fee", "check_in_time", "pets_allowed"):
        make_claim(
            db,
            hid,
            make_run(db, "details", hid),
            snap(db, f"{attribute}.example"),
            attribute,
            "x",
            status="accepted",
        )
    q(
        db,
        "UPDATE content.hotel_summaries SET created_at = now() - interval '1 hour' WHERE hotel_id = :h",
        h=hid,
    )
    assert not queued(db, hid)  # fee, details and room claims are not summarizer input
    make_claim(
        db,
        hid,
        make_run(db, "details", hid),
        snap(db, "nm.example"),
        "name",
        "Test Hotel",
        status="accepted",
    )
    assert queued(db, hid)  # the name is
