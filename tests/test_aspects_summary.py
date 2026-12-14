"""Spec 18: the summarizer reads stored observations. No scout or extractor call in summary
runs, `aspects pending`, facts-only after an empty pass, nothing published after a failed pass."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest
from aspects_fakes import BLOG, FINDER, GUIDE, ReviewLLM, context
from helpers import make_claim, make_run, make_snapshot, q
from sqlalchemy import Connection

from nychotels.agents.review.schemas import Observation
from nychotels.agents.summarizer import eligibility
from nychotels.pipeline.aspects import Identity, collect
from nychotels.pipeline.roles import RunnerContext
from nychotels.pipeline.summaries import (
    ASPECTS_PENDING,
    SummaryReport,
    run_summary,
    stored_inputs,
)
from nychotels.store.hotel_repo import HotelRepo
from nychotels.store.observation_repo import ObservationRepo

WHO = Identity("Brindle Court Hotel", "15 Perry Mews, New York, NY")


@pytest.fixture
def hid(db: Connection) -> uuid.UUID:
    h = q(
        db,
        "INSERT INTO core.hotels (slug, dedupe_key, name, status, published_at)"
        " VALUES ('brindle', 'brindle', 'Brindle Court Hotel', 'published', now()) RETURNING id",
    ).scalar_one()
    make_claim(
        db,
        h,
        make_run(db, "details", h),
        make_snapshot(db, "https://brindle.example/", "brindle.example"),
        "name",
        "Brindle Court Hotel",
        status="accepted",
    )
    return h


def aspects(db: Connection, ctx: RunnerContext, hid: uuid.UUID) -> None:
    asyncio.run(collect(hid, "brindle", WHO, ctx))


def summarize(db: Connection, ctx: RunnerContext, hid: uuid.UUID) -> SummaryReport:
    return asyncio.run(run_summary(HotelRepo(db).get(hid), ctx))


def summarizer_roles(db: Connection, hid: uuid.UUID) -> list[str]:
    return [
        r[0]
        for r in q(
            db,
            "SELECT agent_role::text FROM pipeline.agent_runs WHERE hotel_id = :h"
            " AND agent_role IN ('summarizer', 'review') ORDER BY started_at, agent_role",
            h=hid,
        )
    ]


def test_summary_runs_make_no_scout_or_extractor_call(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    llm = ReviewLLM([GUIDE, FINDER, BLOG])
    ctx = context(db, tmp_path, llm)
    aspects(db, ctx, hid)
    before = len(llm.specs)
    report = summarize(db, ctx, hid)
    assert report.published and report.error is None
    assert set(llm.agents()[before:]) == {"summarizer_writer", "summarizer_judge"}
    roles = q(
        db,
        "SELECT agent_role::text, count(*) FROM pipeline.agent_runs WHERE hotel_id = :h GROUP BY 1",
        h=hid,
    )
    got = {r[0]: r[1] for r in map(tuple, roles) if r[0] in ("summarizer", "review")}
    assert got == {"review": 4, "summarizer": 2}  # scout + 3 extractors; writer + judge
    assert report.editorial_citations > 0


def test_stored_observations_give_the_same_eligibility_as_in_memory_ones(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    ctx = context(db, tmp_path, ReviewLLM([GUIDE, FINDER, BLOG]))
    aspects(db, ctx, hid)
    repo = ObservationRepo(db, ctx.fetcher.store.text)
    stored = stored_inputs(repo, ctx.fetcher.store, hid, 730)
    in_memory = [
        Observation(
            snapshot_id=o.snapshot_id,
            domain=o.domain,
            tier=o.tier,
            theme=o.theme,
            stance=o.stance,
            paraphrase=o.paraphrase,
            evidence_quote=o.evidence_quote,
        )
        for o in repo.all_for(hid)
    ]
    got = eligibility.assess(stored.observations, {"name"}, 12)
    assert got == eligibility.assess(in_memory, {"name"}, 12)
    eligible = {e.theme.value for e in got if e.eligible}
    assert eligible == {"service"}  # amenities is one syndicated source; rooms has one


def test_no_succeeded_review_run_is_aspects_pending(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    llm = ReviewLLM([GUIDE])
    report = summarize(db, context(db, tmp_path, llm), hid)
    assert report.error == ASPECTS_PENDING and not report.published
    assert llm.specs == []  # nothing was called


def test_a_failed_pass_publishes_nothing_and_stays_pending(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    llm = ReviewLLM([GUIDE], scout_fails=True)
    ctx = context(db, tmp_path, llm)
    aspects(db, ctx, hid)
    report = summarize(db, ctx, hid)
    assert report.error == ASPECTS_PENDING and not report.published
    assert (
        q(
            db, "SELECT count(*) FROM content.hotel_summaries WHERE hotel_id = :h", h=hid
        ).scalar_one()
        == 0
    )


def test_a_succeeded_pass_with_no_observations_is_facts_only(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    llm = ReviewLLM([GUIDE], reads={GUIDE: []}, facts=True)
    ctx = context(db, tmp_path, llm)
    aspects(db, ctx, hid)
    assert ObservationRepo(db, ctx.fetcher.store.text).has_succeeded_run(hid)
    report = summarize(db, ctx, hid)
    assert report.published and report.editorial_citations == 0 and report.fact_citations == 1
    assert report.observations == 0


def test_the_report_carries_no_page_text(db: Connection, tmp_path: Path, hid: uuid.UUID) -> None:
    ctx = context(db, tmp_path, ReviewLLM([GUIDE, FINDER]))
    aspects(db, ctx, hid)
    report = summarize(db, ctx, hid)
    from aspects_fakes import DESK_FINDER, DESK_GUIDE

    assert (
        DESK_GUIDE not in report.model_dump_json() and DESK_FINDER not in report.model_dump_json()
    )
