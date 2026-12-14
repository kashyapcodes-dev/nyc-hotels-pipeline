"""Spec 18 aspects pass with a scripted LLM on the fake web: provenance at write, re-runs add,
the page cap, the `review` role, and the window on recompute. No network, no API."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest
from aspects_fakes import (
    AMENITIES,
    BLOG,
    DESK_BLOG,
    DESK_FINDER,
    DESK_GUIDE,
    FINDER,
    GUIDE,
    READS,
    ReviewLLM,
    context,
    no_text,
    obs,
)
from helpers import make_hotel, q
from sqlalchemy import Connection

from nychotels.agents.summarizer.schemas import Stance, Theme
from nychotels.domain.text import quote_in_text
from nychotels.pipeline.aspects import AspectsReport, Identity, collect, recompute
from nychotels.pipeline.roles import RunnerContext
from nychotels.store.observation_repo import (
    AspectRepo,
    NewObservation,
    ObservationRejectedError,
    ObservationRepo,
)

WHO = Identity("Brindle Court Hotel", "15 Perry Mews, New York, NY")


def run(db: Connection, ctx: RunnerContext, hid: uuid.UUID) -> AspectsReport:
    return asyncio.run(collect(hid, "test-hotel", WHO, ctx))


def stored(db: Connection, hid: uuid.UUID) -> list[tuple[int, str, str]]:
    return [
        tuple(r)
        for r in q(
            db,
            "SELECT id, theme::text, stance::text FROM private.observations WHERE hotel_id = :h ORDER BY id",
            h=hid,
        )
    ]


def sources(db: Connection, hid: uuid.UUID) -> dict[str, int]:
    return {a.theme.value: a.sources for a in AspectRepo(db).for_hotel(hid)}


@pytest.fixture
def hid(db: Connection) -> uuid.UUID:
    return make_hotel(db, "test-hotel", "published")


# ------------------------------------------------------------------ write validation
def test_stored_quotes_are_literally_in_their_snapshots(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    ctx = context(db, tmp_path, ReviewLLM([GUIDE, FINDER]))
    report = run(db, ctx, hid)
    repo = ObservationRepo(db, ctx.fetcher.store.text)
    rows = repo.all_for(hid)
    assert report.error is None and report.observations == 4 == len(rows)
    assert all(quote_in_text(o.evidence_quote, ctx.fetcher.store.text(o.snapshot_id)) for o in rows)


def test_a_fabricated_quote_is_a_dropped_count_not_a_row(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    reads = {
        GUIDE: [
            obs(Theme.SERVICE, Stance.POSITIVE, DESK_GUIDE),
            obs(
                Theme.DINING,
                Stance.POSITIVE,
                "The rooftop restaurant serves a superb brunch daily.",
            ),
        ]
    }
    report = run(db, context(db, tmp_path, ReviewLLM([GUIDE], reads)), hid)
    assert report.observations == 1 and report.dropped_quotes == 1
    assert [t for _i, t, _s in stored(db, hid)] == ["service"]


def test_the_repo_rejects_a_quote_not_in_the_snapshot_and_ignores_duplicates(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    ctx = context(db, tmp_path, ReviewLLM([GUIDE]))
    run(db, ctx, hid)
    repo = ObservationRepo(db, ctx.fetcher.store.text)
    first = repo.all_for(hid)[0]
    run_id = q(
        db, "SELECT id FROM pipeline.agent_runs WHERE agent_role = 'review' LIMIT 1"
    ).scalar_one()

    def new(quote: str, stance: Stance = first.stance) -> NewObservation:
        return NewObservation(
            hotel_id=hid,
            theme=first.theme,
            stance=stance,
            snapshot_id=first.snapshot_id,
            paraphrase="p",
            evidence_quote=quote,
            agent_run_id=run_id,
        )

    before = len(stored(db, hid))
    assert repo.add(new(first.evidence_quote)) is False  # the same row again
    with pytest.raises(ObservationRejectedError):
        repo.add(new("Nothing like this sentence is on the page at all."))
    with pytest.raises(ObservationRejectedError):
        repo.add(new("short"))  # under 8 characters
    assert len(stored(db, hid)) == before
    other = Stance.NEGATIVE if first.stance is Stance.POSITIVE else Stance.POSITIVE
    assert repo.add(new(first.evidence_quote, other)) is True  # another stance is its own row


# ------------------------------------------------------------------ aggregation end to end
def test_syndicated_amenities_count_once_and_service_has_two_sources(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    report = run(db, context(db, tmp_path, ReviewLLM([GUIDE, FINDER])), hid)
    assert sources(db, hid) == {"service": 2}  # amenities: one passage on two domains
    assert report.themes_shown == 1 and report.mixed == 0


def test_the_hotels_own_domain_is_stored_but_does_not_count(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    q(
        db,
        "UPDATE core.hotels SET official_url = 'https://www.cityguidenews.example/' WHERE id = :h",
        h=hid,
    )
    run(db, context(db, tmp_path, ReviewLLM([GUIDE, FINDER])), hid)
    assert len(stored(db, hid)) == 4  # stored, so the summarizer still has them
    assert sources(db, hid) == {}  # one outside source left on each theme


def test_a_brand_domain_is_own_too(db: Connection, tmp_path: Path, hid: uuid.UUID) -> None:
    brand = q(
        db,
        "INSERT INTO core.brands (name, official_domains) VALUES ('B', ARRAY['roomfinder.example'])"
        " RETURNING id",
    ).scalar_one()
    q(db, "UPDATE core.hotels SET brand_id = :b WHERE id = :h", b=brand, h=hid)
    ctx = context(db, tmp_path, ReviewLLM([GUIDE, FINDER]))
    run(db, ctx, hid)
    assert ObservationRepo(db, ctx.fetcher.store.text).own_domains(hid) == {"roomfinder.example"}
    assert sources(db, hid) == {}


# ------------------------------------------------------------------ window
def age(db: Connection, hid: uuid.UUID, days: int) -> None:
    q(
        db,
        "UPDATE private.observations SET observed_at = now() - make_interval(days => :d) WHERE hotel_id = :h",
        d=days,
        h=hid,
    )


def test_window_729_is_in_and_731_is_out_and_recompute_deletes(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    ctx = context(db, tmp_path, ReviewLLM([GUIDE, FINDER]))
    run(db, ctx, hid)
    age(db, hid, 729)
    recompute(db, hid, ctx.settings)
    assert sources(db, hid) == {"service": 2}
    age(db, hid, 731)
    out = recompute(db, hid, ctx.settings)
    assert out.shown == 0 and out.deleted == 1
    assert sources(db, hid) == {}
    assert len(stored(db, hid)) == 4  # the rows themselves are never deleted


# ------------------------------------------------------------------ re-runs add
def test_a_rerun_passes_covered_pages_to_the_scout_drops_them_and_adds(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    ctx = context(db, tmp_path, ReviewLLM([GUIDE, FINDER]))
    run(db, ctx, hid)
    old = stored(db, hid)
    llm = ReviewLLM([GUIDE, FINDER, BLOG])
    second = run(db, context(db, tmp_path, llm), hid)
    task = llm.task_of("review_scout")
    assert GUIDE in task and FINDER in task and BLOG not in task  # covered pages are listed
    assert second.dropped_covered == 2 and second.pages == 1
    assert llm.agents().count("review_extract") == 1  # only the new page is read
    now = stored(db, hid)
    assert now[: len(old)] == old and len(now) == len(old) + 2  # old rows intact, no duplicates
    assert sources(db, hid) == {"service": 3}


def test_the_first_pass_task_is_one_line(db: Connection, tmp_path: Path, hid: uuid.UUID) -> None:
    llm = ReviewLLM([GUIDE])
    run(db, context(db, tmp_path, llm), hid)
    assert llm.task_of("review_scout") == "Hotel: Brindle Court Hotel (15 Perry Mews, New York, NY)"


def test_eight_covered_pages_make_no_pass(db: Connection, tmp_path: Path, hid: uuid.UUID) -> None:
    run(db, context(db, tmp_path, ReviewLLM([GUIDE, FINDER])), hid)
    llm = ReviewLLM([BLOG])
    report = run(db, context(db, tmp_path, llm, max_pages=2), hid)  # 2 covered of a cap of 2
    assert report.skipped and llm.specs == []
    assert (
        q(
            db,
            "SELECT count(*) FROM pipeline.agent_runs WHERE agent_role = 'review' AND hotel_id = :h",
            h=hid,
        ).scalar_one()
        == 3
    )


def test_room_under_the_cap_limits_new_pages(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    run(db, context(db, tmp_path, ReviewLLM([GUIDE, FINDER])), hid)
    pages = {BLOG: "wren_blog.html"}
    for i in range(3):  # more fresh pages than room
        pages[f"https://www.travelnotes.example/extra-{i}"] = "wren_blog.html"
    reads = {**READS, **{u: [obs(Theme.SERVICE, Stance.POSITIVE, DESK_BLOG)] for u in pages}}
    llm = ReviewLLM([*pages], reads)
    ctx = context(
        db,
        tmp_path,
        llm,
        {**{GUIDE: "brindle_guide.html", FINDER: "brindle_roomfinder.html"}, **pages},
        max_pages=5,
    )
    report = run(db, ctx, hid)  # 2 covered, 5 cap: up to 3 new
    assert report.pages == 3 and llm.agents().count("review_extract") == 3


# ------------------------------------------------------------------ run role and failure
def test_review_runs_are_review_role_and_never_summarizer_runs(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    llm = ReviewLLM([GUIDE, FINDER])
    run(db, context(db, tmp_path, llm), hid)
    roles = q(
        db,
        "SELECT agent_role::text, count(*) FROM pipeline.agent_runs WHERE hotel_id = :h GROUP BY 1",
        h=hid,
    ).all()
    assert [tuple(r) for r in roles] == [("review", 3)]  # one scout, two extractors
    assert set(llm.agents()) == {"review_scout", "review_extract"}


def test_a_failed_scout_stores_nothing_and_reports_an_error(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    report = run(db, context(db, tmp_path, ReviewLLM([GUIDE], scout_fails=True)), hid)
    assert report.error and report.observations == 0 and stored(db, hid) == []
    assert not ObservationRepo(db, no_text).has_succeeded_run(hid)


def test_a_guest_review_platform_is_never_fetched(
    db: Connection, tmp_path: Path, hid: uuid.UUID
) -> None:
    ctx = context(db, tmp_path, ReviewLLM(["https://www.tripadvisor.com/Hotel_Review-brindle"]))
    pages = ctx.fetcher.pages  # type: ignore[attr-defined]
    pages["https://www.tripadvisor.com/Hotel_Review-brindle"] = "brindle_guide.html"
    report = run(db, ctx, hid)
    assert ctx.fetcher.requested == [] and report.pages == 0  # type: ignore[attr-defined]
    assert stored(db, hid) == []


def test_reports_carry_no_page_text(db: Connection, tmp_path: Path, hid: uuid.UUID) -> None:
    report = run(db, context(db, tmp_path, ReviewLLM([GUIDE, FINDER])), hid)
    dump = report.model_dump_json() + repr(report)
    for text in (DESK_GUIDE, DESK_FINDER, AMENITIES):
        assert text not in dump
