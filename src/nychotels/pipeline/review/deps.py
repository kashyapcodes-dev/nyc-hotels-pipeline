"""Review wiring: `ReviewDeps` (database, config, reviewer, optional fetcher and note reader)
and the serve-time checks. Shared by the review UI, the CLI and the note backfill."""

from __future__ import annotations

import asyncio
import ipaddress
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import Connection, Engine

from nychotels.domain.roles import DbRole
from nychotels.harness.llm import LLM
from nychotels.paths import PROJECT_ROOT
from nychotels.pipeline import gate
from nychotels.pipeline.run_report import RunSummary
from nychotels.pipeline.session import run_free_steps
from nychotels.pipeline.worker import default_runners
from nychotels.settings import (
    NeighborhoodConfig,
    Settings,
    SourcesConfig,
    load_neighborhoods,
    load_sources,
)
from nychotels.sources.fetcher import Fetcher
from nychotels.sources.snapshots import SnapshotStore
from nychotels.store.db import make_engine

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8001


class ServeRefused(RuntimeError):
    """`hotels review serve` will not start."""


def check_serve(host: str, reviewer_id: str | None) -> None:
    """Loopback only (no auth in the MVP), and every resolution needs a reviewer id."""
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False  # a hostname could resolve anywhere
    if not loopback:
        raise ServeRefused(f"refusing to bind {host!r}: the review UI serves loopback only")
    if not reviewer_id or not reviewer_id.strip():
        raise ServeRefused("REVIEWER_ID is not set: resolutions must name a reviewer")


@dataclass(frozen=True)
class ReviewDeps:
    engine: Engine
    settings: Settings
    sources: SourcesConfig
    neighborhoods: Sequence[NeighborhoodConfig]
    reviewer_id: str
    snapshot_dir: Path = PROJECT_ROOT  # base of var/snapshots (tests: a tmp dir)
    # a fetcher over an autocommit connection (research again); None = the real one
    fetcher: Callable[[Connection], Fetcher] | None = None
    # reads reviewer notes for stated facts (`apply_note`); None = notes stay plain text
    llm: LLM | None = None
    # runs the free after-publish passes for the slugs a review published; None = skipped
    after_publish: Callable[[Sequence[str]], Awaitable[RunSummary]] | None = None

    @classmethod
    def from_settings(cls, settings: Settings, reviewer_id: str, llm: LLM | None) -> ReviewDeps:
        """The real wiring (database, config files), shared by the review UI and the CLI."""
        engine = make_engine(settings.runtime.db_url(DbRole.OWNER))
        runners = default_runners()  # kept: the places runner caches its parsed extracts

        one_at_a_time = asyncio.Lock()

        async def after_publish(slugs: Sequence[str]) -> RunSummary:
            # routing calls and parsing the places extracts block: keep them off the UI's loop
            async with one_at_a_time:
                return await asyncio.to_thread(
                    asyncio.run, run_free_steps(settings, engine, slugs, runners)
                )

        return cls(
            after_publish=after_publish,
            engine=engine,
            settings=settings,
            sources=load_sources(),
            neighborhoods=load_neighborhoods(),
            reviewer_id=reviewer_id,
            llm=llm,
        )

    def gate_deps(self) -> gate.GateDeps:
        return gate.GateDeps(
            engine=self.engine,
            scoring=self.settings.scoring,
            sources=self.sources,
            neighborhoods=self.neighborhoods,
        )

    def store(self, conn: Connection) -> SnapshotStore:
        return SnapshotStore(conn, self.sources, base_dir=self.snapshot_dir)

    def make_fetcher(self, conn: Connection) -> Fetcher:
        if self.fetcher is not None:
            return self.fetcher(conn)
        return Fetcher(self.store(conn), self.settings.fetch, self.sources)
