"""Composition root: the one place that wires connections, fetcher, model client and orchestrator.

`runtime()` builds the snapshot store, a fetcher and an LLM client for one of three modes (plain
live, record, replay) and closes both on exit. `orchestrator()` turns a runtime plus an engine
into the `Orchestrator` every pipeline entry point (`hotels run`, replay, refresh) runs.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from sqlalchemy import Connection, Engine

from nychotels.harness.cassette import Cassette, CassetteMode
from nychotels.harness.llm import LLMClient
from nychotels.harness.llm_cli import LLMBackend, make_llm
from nychotels.paths import REPO_ROOT
from nychotels.pipeline.orchestrator import Orchestrator
from nychotels.settings import Settings, SourcesConfig, load_neighborhoods, load_sources
from nychotels.sources.fetch_log import RecordingFetcher, ReplayFetcher
from nychotels.sources.fetcher import Fetcher
from nychotels.sources.ports import FetchPort
from nychotels.sources.snapshots import SnapshotStore


class Mode(StrEnum):
    LIVE = "live"  # real fetcher and API, nothing recorded
    RECORD = "record"  # real fetcher and API; LLM cassette and fetch log kept in `directory`
    REPLAY = "replay"  # cassette and fetch log read from `directory`: no network, no API


@dataclass(frozen=True)
class Runtime:
    conn: Connection  # the autocommit connection the store writes snapshots through
    sources: SourcesConfig
    store: SnapshotStore
    fetcher: FetchPort
    llm: LLMBackend
    recorder: (
        RecordingFetcher | None
    )  # set in RECORD mode: `recorder.save(dir)` writes the fetch log


def fetch_only(settings: Settings, conn: Connection) -> Fetcher:
    """The polite fetcher over `conn`'s snapshot store, no model client (the caller closes it)."""
    sources = load_sources()
    return Fetcher(SnapshotStore(conn, sources), settings.fetch, sources)


@asynccontextmanager
async def runtime(
    settings: Settings,
    mode: Mode,
    conn: Connection,
    *,
    directory: Path | None = None,
    adopt: bool = False,
) -> AsyncIterator[Runtime]:
    """Snapshots go through `conn`; `adopt` lets a replay re-create snapshots from the log."""
    sources = load_sources()
    store = SnapshotStore(conn, sources)
    recorder: RecordingFetcher | None = None
    fetcher: FetchPort
    if mode is Mode.LIVE:
        fetcher = Fetcher(store, settings.fetch, sources)
        llm = make_llm(settings)
    else:
        assert directory is not None, f"{mode} needs a directory"
        if mode is Mode.RECORD:
            fetcher = recorder = RecordingFetcher(Fetcher(store, settings.fetch, sources))
            llm = LLMClient(settings, cassette=Cassette(CassetteMode.RECORD, directory))
        else:
            fetcher = ReplayFetcher(store, sources, directory, adopt=adopt)
            llm = LLMClient(settings, cassette=Cassette(CassetteMode.REPLAY, directory))
    try:
        yield Runtime(
            conn=conn, sources=sources, store=store, fetcher=fetcher, llm=llm, recorder=recorder
        )
    finally:
        await fetcher.aclose()
        await llm.close()


def orchestrator(settings: Settings, engine: Engine, rt: Runtime) -> Orchestrator:
    """`rt.conn` must be an autocommit connection (the orchestrator's `log_conn`)."""
    return Orchestrator(
        engine=engine,
        log_conn=rt.conn,
        settings=settings,
        sources=rt.sources,
        neighborhoods=load_neighborhoods(),
        llm=rt.llm,
        fetcher=rt.fetcher,
        git_sha=git_sha(),
    )


def git_sha(root: Path = REPO_ROOT) -> str | None:
    """HEAD's commit, read from `.git` files. No `git` subprocess: forking a process that
    holds DB, HTTP and tracing threads segfaulted on macOS (live e2e 13)."""
    try:
        git = root / ".git"
        if git.is_file():  # worktree: "gitdir: <path>"
            git = (root / git.read_text().split(":", 1)[1].strip()).resolve()
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref: "):
            return head  # detached
        ref = head.removeprefix("ref: ")
        common = git
        if (git / "commondir").is_file():
            common = (git / (git / "commondir").read_text().strip()).resolve()
        for base in (git, common):
            if (base / ref).is_file():
                return (base / ref).read_text().strip()
        for line in (common / "packed-refs").read_text().splitlines():
            sha, _, name = line.partition(" ")
            if name == ref:
                return sha
    except OSError:
        return None
    return None
