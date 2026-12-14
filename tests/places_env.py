"""Spec 15 test environment: a published hotel in a committing database, extracts registered as
snapshots, and an orchestrator whose only working role is `places` (the others do nothing)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from harness_fakes import FakeLLM
from places_fakes import AS_OF, World, cfg
from refresh_fakes import published_hotel
from source_fakes import make_fetcher
from sqlalchemy import Engine, text

from nychotels.domain.models import AgentRole
from nychotels.pipeline import orchestrator as orch_mod
from nychotels.pipeline.orchestrator import Orchestrator, RunOptions
from nychotels.pipeline.passes import PASSES
from nychotels.pipeline.places_step import PlacesRunner
from nychotels.pipeline.roles import RunnerContext, TaskInput, TaskOutcome
from nychotels.pipeline.run_report import RunSummary
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.sources.places import PlacesSnapshots
from nychotels.sources.snapshots import SnapshotStore


class Nothing:
    """A role that does nothing (these scenarios are about `places`)."""

    def __init__(self, role: AgentRole) -> None:
        self.role = role

    async def run(self, task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        return TaskOutcome(ok=True)


def runners(places: PlacesRunner | None = None) -> dict[AgentRole, Any]:
    out: dict[AgentRole, Any] = {
        role: Nothing(role)
        for role in (AgentRole.EXPLORER, AgentRole.SYSTEM, AgentRole.DETAILS, AgentRole.ROOM)
    }
    out[AgentRole.VERIFIER] = Nothing(AgentRole.VERIFIER)
    out[AgentRole.PLACES] = places or PlacesRunner(cfg(), AS_OF)
    return out


def publish_edison(engine: Engine, tmp_path: Path) -> uuid.UUID:
    """The default published hotel of `refresh_fakes` (Hotel Edison, accepted geo)."""
    return published_hotel(engine, tmp_path)[0]


def register(engine: Engine, tmp_path: Path, world: World, as_of: date = AS_OF) -> PlacesSnapshots:
    """Commit the world's extracts as snapshots (newer than any registered before)."""
    with engine.begin() as conn:
        store = SnapshotStore(conn, load_sources(), base_dir=tmp_path)
        return world.register(store, as_of=as_of)


def orchestrate(
    engine: Engine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role_runners: dict[AgentRole, Any] | None = None,
    options: RunOptions | None = None,
) -> RunSummary:
    """`hotels run` with the places pass and nothing else working (summaries are skipped)."""

    monkeypatch.setattr(
        orch_mod, "PASSES", tuple(p for p in PASSES if p.name not in {"summary", "aspects"})
    )
    with engine.connect() as raw:
        log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        orch = Orchestrator(
            engine=engine,
            log_conn=log_conn,
            settings=load_settings(),
            sources=load_sources(),
            neighborhoods=load_neighborhoods(),
            llm=FakeLLM([]),
            fetcher=make_fetcher(log_conn, tmp_path),
            runners=role_runners or runners(),
            places_cfg=cfg(),
        )
        return asyncio.run(orch.run(options or RunOptions(skip_backoff=True)))


def rows(engine: Engine, sql: str, **p: Any) -> list[tuple[Any, ...]]:
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(text(sql), p)]
