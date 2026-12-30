"""Issue #7 AC-14: a reviewer accepts a left-out 2nd or 3rd station, on real commits."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import db_url_for_tests, recreate_database
from helpers import make_hotel, make_run
from sqlalchemy import Engine
from test_review import REVIEWER, TAG, deps_gate, one, rows
from test_station_views import _contradict, _hotel_facts, published_view, station
from typer.testing import CliRunner

from nychotels.cli import app
from nychotels.pipeline import gate, review
from nychotels.pipeline.review import ReviewDeps, ReviewError
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.store.db import init_db


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_accept_station"))
    init_db(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def deps(engine: Engine, tmp_path: Path) -> ReviewDeps:
    return ReviewDeps(
        engine=engine,
        settings=load_settings(),
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
        reviewer_id=REVIEWER,
        snapshot_dir=tmp_path,
    )


def published_hotel(engine: Engine) -> uuid.UUID:
    """Published with its closest station and the 3rd; the 2nd is left out (both facts
    contradicted). A summary is published after the gate run."""
    with engine.begin() as db:
        h = make_hotel(db, "h")
        _hotel_facts(db, h)
        station(db, h, "Near", distance=100, status="candidate", claim="pending")
        second = station(db, h, "Second", distance=200, status="candidate", claim="pending")
        station(db, h, "Third", distance=300, status="candidate", claim="pending")
        _contradict(db, h, second, "lines")
        _contradict(db, h, second, "walk_minutes")
    gate.evaluate(h, deps_gate(engine))
    with engine.begin() as db:
        run = make_run(db, "summarizer", h)
    one(
        engine,
        "INSERT INTO content.hotel_summaries (hotel_id, version, status, headline, body_md,"
        " template_version, agent_run_id) VALUES (:h, 1, 'published', 'H', 'B', 't', :r)"
        " RETURNING id",
        h=h,
        r=run,
    )
    assert names(engine, h) == ["Near", "Third"]
    return h


def names(engine: Engine, hotel: uuid.UUID) -> list[str]:
    with engine.connect() as db:
        return [s["name"] for s in published_view(db, hotel)[1]]


def accept(deps: ReviewDeps, rank: int, slug: str = "h", reason: str = TAG) -> review.Resolution:
    return asyncio.run(review.accept_station(deps, slug, rank, reason, "checked on the MTA map"))


def counts(engine: Engine) -> list[tuple[object, ...]]:
    return rows(
        engine,
        "SELECT (SELECT count(*) FROM evidence.claims),"
        " (SELECT count(*) FROM pipeline.review_queue),"
        " (SELECT count(*) FROM audit.review_events)",
    )


def test_ac14_accepting_the_2nd_station_lists_it_at_its_distance_position(
    engine: Engine, deps: ReviewDeps
) -> None:
    h = published_hotel(engine)
    out = accept(deps, 2)
    assert out.decision == "published"
    assert names(engine, h) == ["Near", "Second", "Third"]
    assert sorted(
        rows(
            engine,
            "SELECT attribute, action::text, actor, reason_tag::text, human_value"
            " FROM audit.review_events",
        )
    ) == [
        ("lines", "approve", REVIEWER, TAG, ["N", "R"]),
        ("walk_minutes", "approve", REVIEWER, TAG, 3),
    ]
    assert rows(engine, "SELECT DISTINCT status::text, resolved_by FROM pipeline.review_queue") == [
        ("approved", REVIEWER)
    ]
    assert rows(engine, "SELECT 1 FROM pipeline.v_queue_summary") == []


def test_ac14_only_the_unaccepted_fact_is_added(engine: Engine, deps: ReviewDeps) -> None:
    h = published_hotel(engine)
    with engine.begin() as db:
        third = db.exec_driver_sql(
            "SELECT id FROM core.nearby_places WHERE name = 'Third'"
        ).scalar_one()
        _contradict(db, h, third, "lines")
    gate.evaluate(h, deps_gate(engine))
    assert names(engine, h) == ["Near"]
    accept(deps, 3)
    assert names(engine, h) == ["Near", "Third"]
    assert rows(engine, "SELECT attribute FROM audit.review_events") == [("lines",)]


@pytest.mark.parametrize(
    ("setup", "slug", "rank", "reason", "message"),
    [
        (None, "nope", 2, TAG, "not found"),
        (None, "h", 1, TAG, "rank"),
        (None, "h", 2, "because", "reason is required"),
        (None, "h", 3, TAG, "already accepted"),
        ("UPDATE core.hotels SET status = 'needs_review'", "h", 2, TAG, "published"),
        (
            "UPDATE core.nearby_places SET distance_m = NULL WHERE name = 'Third'",
            "h",
            3,
            TAG,
            "no station",
        ),
        # `walk_minutes` sorts after `lines`: the refusal must also undo the `lines` writes
        (
            "UPDATE evidence.claims SET status = 'superseded' WHERE attribute = 'walk_minutes'",
            "h",
            2,
            TAG,
            "no live system claim",
        ),
    ],
)
def test_ac14_refusals_write_nothing(
    engine: Engine,
    deps: ReviewDeps,
    setup: str | None,
    slug: str,
    rank: int,
    reason: str,
    message: str,
) -> None:
    published_hotel(engine)
    if setup:
        with engine.begin() as db:
            db.exec_driver_sql(setup)
    before = counts(engine)
    with pytest.raises(ReviewError, match=message):
        accept(deps, rank, slug, reason)
    assert counts(engine) == before


def test_ac14_cli_accept_station(
    deps: ReviewDeps, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = published_hotel(engine)
    monkeypatch.setenv("REVIEWER_ID", REVIEWER)
    monkeypatch.setattr(ReviewDeps, "from_settings", lambda *_: deps)
    args = ["review", "accept-station", "h", "--rank", "2", "--reason", TAG]
    done = CliRunner().invoke(app, args)
    assert done.exit_code == 0, done.output
    assert "Gate: published" in done.output
    assert names(engine, h) == ["Near", "Second", "Third"]
    again = CliRunner().invoke(app, args)
    assert again.exit_code == 1
    assert "already accepted" in again.output
