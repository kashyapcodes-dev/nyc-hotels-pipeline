"""Spec 18 in `hotels refresh` and `hotels run`: the real `Refresher` and `Orchestrator` aspects
steps with a scripted review LLM on the fake web. Who is worked is decided by the code under
test (the test only sets how old each hotel's last review run is)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from aspects_fakes import FINDER, GUIDE, ReviewLLM
from conftest import db_url_for_tests, recreate_database
from sqlalchemy import Engine, text

from evals.fixtures.web import FixtureFetcher, eval_sources
from nychotels.domain.models import AgentRole
from nychotels.pipeline import orchestrator as orch_mod
from nychotels.pipeline import passes as passes_mod
from nychotels.pipeline.orchestrator import Orchestrator, RunOptions
from nychotels.pipeline.passes import PASSES, RECOMPUTE_KEY
from nychotels.pipeline.refresh import Refresher, RefreshOptions
from nychotels.pipeline.roles import RunnerContext, TaskInput, TaskOutcome
from nychotels.settings import Settings, load_neighborhoods, load_settings
from nychotels.sources.snapshots import SnapshotStore
from nychotels.store.db import init_db

PAGES = {GUIDE: "brindle_guide.html", FINDER: "brindle_roomfinder.html"}
NAMES = {"hotel-a167": "Alpha 167", "hotel-b165": "Bravo 165", "hotel-c170": "Charlie 170"}
AGE = {"hotel-a167": 167, "hotel-b165": 165, "hotel-c170": 170}


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_aspects_refresh_test"))
    init_db(eng)
    yield eng
    eng.dispose()


def seed(engine: Engine) -> None:
    """Three published hotels whose last succeeded review run is 167, 165 and 170 days old."""
    with engine.begin() as c:
        for slug, name in NAMES.items():
            hid = c.execute(
                text(
                    "INSERT INTO core.hotels (slug, dedupe_key, name, status, published_at)"
                    " VALUES (:s, :s, :n, 'published', now()) RETURNING id"
                ),
                {"s": slug, "n": name},
            ).scalar_one()
            c.execute(
                text(
                    "INSERT INTO pipeline.agent_runs (agent_role, agent_version, prompt_version,"
                    " model, trace_id, hotel_id, status, started_at, ended_at) VALUES ('review',"
                    " 't', 't', 'none', :t, :h, 'succeeded', now() - make_interval(days => :d),"
                    " now() - make_interval(days => :d))"
                ),
                {"t": slug.replace("-", "") + "0" * 20, "h": hid, "d": AGE[slug]},
            )


def llm() -> ReviewLLM:
    return ReviewLLM({name: [GUIDE, FINDER] for name in NAMES.values()})


def build(
    engine: Engine, log_conn: Any, tmp_path: Any, fake: ReviewLLM, settings: Settings | None = None
) -> Orchestrator:
    sources = eval_sources()
    cfg = settings or load_settings()
    return Orchestrator(
        engine=engine,
        log_conn=log_conn,
        settings=cfg,
        sources=sources,
        neighborhoods=load_neighborhoods(),
        llm=fake,
        fetcher=FixtureFetcher(
            SnapshotStore(log_conn, sources, base_dir=tmp_path), cfg.fetch, sources, PAGES
        ),
        runners={r: Nothing(r) for r in AgentRole},
    )


class Nothing:
    def __init__(self, role: AgentRole) -> None:
        self.role = role

    async def run(self, task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        return TaskOutcome(ok=True)


def refresh(engine: Engine, tmp_path: Any, fake: ReviewLLM, settings: Settings | None = None):  # type: ignore[no-untyped-def]
    with engine.connect() as raw:
        log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        orch = build(engine, log_conn, tmp_path, fake, settings)
        return asyncio.run(Refresher(orch).run(RefreshOptions(skip_backoff=True)))


def statuses(engine: Engine) -> dict[str, str]:
    with engine.connect() as c:
        return {r[0]: r[1] for r in c.execute(text("SELECT slug, status::text FROM core.hotels"))}


def test_refresh_works_the_due_hotels_and_skips_the_fresh_one(
    engine: Engine, tmp_path: Any
) -> None:
    seed(engine)
    fake = llm()
    out = refresh(engine, tmp_path, fake)
    assert not out.failed and not out.budget_exhausted
    assert sorted(r.slug for r in out.aspects) == ["hotel-a167", "hotel-c170"]  # 167 and 170: due
    assert all(r.error is None and r.observations > 0 for r in out.aspects)
    scouted = {str(s.messages[0]) for s in fake.specs if s.agent == "review_scout"}
    assert len(scouted) == 2 and not any("Bravo 165" in t for t in scouted)  # 165: not worked
    assert statuses(engine) == dict.fromkeys(NAMES, "published")


def test_refresh_stops_at_the_run_budget(engine: Engine, tmp_path: Any) -> None:
    seed(engine)
    base = load_settings()
    capped = base.model_copy(update={"budgets": base.budgets.model_copy(update={"run_usd": 0.0})})
    fake = llm()
    out = refresh(engine, tmp_path, fake, capped)
    assert out.budget_exhausted and out.aspects == [] and fake.specs == []
    assert statuses(engine) == dict.fromkeys(NAMES, "published")


def test_a_failing_hotel_lands_in_failed_and_the_others_still_run(
    engine: Engine, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(engine)
    real = passes_mod.run_aspects

    async def flaky(hotel: Any, ctx: RunnerContext) -> Any:
        if hotel.slug == "hotel-a167":
            raise RuntimeError("boom")
        return await real(hotel, ctx)

    monkeypatch.setattr(passes_mod, "run_aspects", flaky)
    out = refresh(engine, tmp_path, llm())  # does not raise
    assert out.failed == {"hotel-a167": "RuntimeError"}
    assert [r.slug for r in out.aspects] == ["hotel-c170"]
    assert statuses(engine) == dict.fromkeys(NAMES, "published")


def test_a_recompute_error_is_reported_and_the_refresh_goes_on(
    engine: Engine, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(engine)

    def broken(*a: object, **k: object) -> Any:
        raise RuntimeError("db down")

    monkeypatch.setattr(passes_mod, "recompute_published", broken)
    out = refresh(engine, tmp_path, llm())
    assert out.failed == {"aspects recompute": "RuntimeError"}
    assert sorted(r.slug for r in out.aspects) == ["hotel-a167", "hotel-c170"]


def test_a_recompute_error_never_fails_hotels_run(
    engine: Engine, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(engine)

    def broken(*a: object, **k: object) -> Any:
        raise RuntimeError("db down")

    with engine.begin() as c:  # `hotels run` works hotels whose last run is over the 180-day TTL
        c.execute(
            text(
                "UPDATE pipeline.agent_runs SET started_at = now() - interval '181 days',"
                " ended_at = now() - interval '181 days' WHERE agent_role = 'review'"
            )
        )
    monkeypatch.setattr(passes_mod, "recompute_published", broken)
    monkeypatch.setattr(
        orch_mod, "PASSES", tuple(p for p in PASSES if p.name == "aspects")
    )  # room, summary and places are not this test's subject
    with engine.connect() as raw:
        log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        summary = asyncio.run(
            build(engine, log_conn, tmp_path, llm()).run(RunOptions(skip_backoff=True))
        )
    assert summary.failed == {RECOMPUTE_KEY: "RuntimeError"}
    assert summary.aspects_recomputed == 0
    assert (
        sorted(r.slug for r in summary.aspects) == ["hotel-a167", "hotel-b165", "hotel-c170"]
        or len(summary.aspects) == 2
    )
