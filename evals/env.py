"""Eval environment: what one case run is given, and the setup every pipeline-driven suite shares.

`CaseRun` is the per-case plumbing the runner builds (settings, budgeted LLM, throwaway
database, scratch dir for snapshot bodies). `eval_env()` turns it into the world a suite drives:
a hotel on the fake web (fixture fetcher + search), the runner context, and two connections
(`main` for work, `log` autocommit for snapshots and run logs). The fetcher is closed on exit.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from sqlalchemy import Connection, Engine

from evals.cases import EVALS_DIR, Hotel
from evals.fixtures.web import FixtureFetcher, eval_sources
from evals.spend import BudgetedLLM
from nychotels.domain.models import SeedHotel
from nychotels.harness.cassette import TEST_CASSETTES
from nychotels.pipeline.roles import RunnerContext, TaskOutcome
from nychotels.settings import Settings, SourcesConfig, load_neighborhoods
from nychotels.sources.search import FixtureSearch, SearchResult
from nychotels.sources.snapshots import SnapshotStore
from nychotels.store.hotel_repo import HotelRef, HotelRepo

CASSETTE_ROOT = TEST_CASSETTES / "evals"


class Mode(StrEnum):
    REPLAY = "replay"
    LIVE = "live"
    RECORD = "record"


class CaseSetupError(RuntimeError):
    """The case itself is broken (e.g. the planted claim's own quote is not on its page)."""


@dataclass
class CaseRun:
    """What the runner hands a suite for one case run."""

    settings: Settings
    llm: BudgetedLLM
    engine: Engine
    bodies: Path


@dataclass
class EvalEnv:
    """One hotel on the fake web, ready for a pipeline step."""

    run: CaseRun
    sources: SourcesConfig
    main: Connection
    log: Connection
    store: SnapshotStore
    hotel: HotelRef
    fetcher: FixtureFetcher
    ctx: RunnerContext


@asynccontextmanager
async def eval_env(
    run: CaseRun | None,
    hotel: Hotel,
    pages: Mapping[str, str],
    search: Mapping[str, Sequence[SearchResult]],
) -> AsyncIterator[EvalEnv]:
    """Seed `hotel`, serve `pages`/`search` as the fake web, close the fetcher on exit."""
    if run is None:
        raise CaseSetupError("this suite needs a database and an LLM")
    settings = run.settings
    sources = eval_sources()
    with run.engine.connect() as main, run.engine.connect() as raw_log:
        log = raw_log.execution_options(isolation_level="AUTOCOMMIT")
        store = SnapshotStore(log, sources, base_dir=run.bodies)
        row = HotelRepo(log).add_seeded(SeedHotel(name=hotel.name, address=hotel.address))
        fetcher = FixtureFetcher(store, settings.fetch, sources, dict(pages))
        ctx = RunnerContext(
            conn=main,
            settings=settings,
            neighborhoods=load_neighborhoods(),
            llm=run.llm,
            fetcher=fetcher,
            snapshots=fetcher.store,
            search=FixtureSearch(dict(search)),
            log_conn=log,
        )
        try:
            yield EvalEnv(run, sources, main, log, store, row, fetcher, ctx)
        finally:
            await fetcher.aclose()


def read_page(name: str) -> str:
    return (EVALS_DIR / "fixtures" / "pages" / name).read_text(encoding="utf-8")


def outcome_error(out: TaskOutcome) -> str | None:
    return None if out.ok else (out.error or "task failed")


def own_cassette(case: _Keyed) -> Path:
    """The case's own recordings: `tests/cassettes/evals/<suite>/<case>/`."""
    return CASSETTE_ROOT / case.suite / case.id


class _Keyed(Protocol):
    @property
    def suite(self) -> str: ...
    @property
    def id(self) -> str: ...
