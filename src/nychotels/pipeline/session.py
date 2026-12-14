"""One `hotels run` with its wiring: connections, fetcher, model client, recording and replay.

A live run that starts from untouched data (no claims, no tasks) records
`var/cassettes-live/run/`: LLM cassette, fetch log, and a manifest with the seeds and the
decisions. `replay` rebuilds those seeds in a throwaway database, reruns offline from the
recording and the stored page bodies, and reports every decision that differs. The real
database is never touched by a replay.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from sqlalchemy import Engine

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import SeedHotel
from nychotels.domain.roles import DbRole
from nychotels.harness.cassette import LIVE_CASSETTES
from nychotels.harness.llm_cli import cli_backend_selected
from nychotels.obs.logging import get_logger
from nychotels.pipeline import airports
from nychotels.pipeline.composition import Mode, orchestrator, runtime
from nychotels.pipeline.orchestrator import Orchestrator, RunOptions
from nychotels.pipeline.refresh import Refresher, RefreshOptions, RefreshSummary
from nychotels.pipeline.run_report import HotelDecision, RunSummary
from nychotels.pipeline.worker import Runners
from nychotels.settings import Settings, load_routing
from nychotels.sources.neighborhoods import seed_neighborhoods
from nychotels.store.db import ephemeral_database, make_engine
from nychotels.store.hotel_repo import HotelRepo

log = get_logger(__name__)

RECORDING = LIVE_CASSETTES / "run"
MANIFEST = "run.json"


class ReplayError(RuntimeError):
    """There is no recording that can be replayed as asked."""


class SeededHotel(FrozenModel):
    slug: str
    seed: SeedHotel


class Manifest(FrozenModel):
    profile: str | None
    limit: int | None
    hotel: str | None
    seeds: list[SeededHotel]
    decisions: list[HotelDecision]


class LiveRun(FrozenModel):
    summary: RunSummary
    recorded: str | None  # where, or None if this run cannot be replayed
    not_recorded: str | None = None  # why


class Replay(FrozenModel):
    summary: RunSummary
    differences: list[str]


def routing(settings: Settings) -> airports.Routing:
    cfg = load_routing()
    return airports.Routing(engines=airports.default_engines(settings.routing, cfg), cfg=cfg)


async def _run_with_airports(
    orch: Orchestrator, settings: Settings, options: RunOptions
) -> RunSummary:
    """Spec 16: a broken routing config skips the airports pass, never the run."""
    try:
        wired = routing(settings)
    except Exception as e:
        log.warning("airports_skipped", error_type=type(e).__name__)
        summary = await orch.run(options)
        note = f"airports step skipped: {type(e).__name__}"
        return summary.model_copy(update={"airports_note": note})
    return await replace(orch, routing=wired).run(options)


def run_mode() -> Mode:
    """`hotels run` records for replay, except on the claude-cli backend (no cassette: live)."""
    return Mode.LIVE if cli_backend_selected() else Mode.RECORD


async def run_live(settings: Settings, options: RunOptions, directory: Path = RECORDING) -> LiveRun:
    engine = make_engine(settings.runtime.db_url(DbRole.OWNER))
    with engine.begin() as conn:
        hotels = HotelRepo(conn)
        fresh = hotels.untouched()
        seeds = [
            SeededHotel(slug=h.slug, seed=SeedHotel(name=h.name, address=h.seed_address))
            for h in hotels.all()
            if h.seed_address
        ]
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as stage_dir:
        stage = Path(stage_dir)
        with engine.connect() as raw:
            log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
            # the subscription backend has no cassette: run live, record nothing
            mode = run_mode()
            rec_dir = None if mode is Mode.LIVE else stage
            async with runtime(settings, mode, log_conn, directory=rec_dir) as rt:
                orch = orchestrator(settings, engine, rt)
                summary = await _run_with_airports(orch, settings, options)
        why = None
        if rt.recorder is None:
            why = "the claude-cli backend does not record"
        elif options.seed_batch is not None:
            why = "it was scoped to a seed batch"
        elif not fresh:
            why = "it did not start from untouched data"
        elif summary.budget_exhausted:
            why = "it stopped at the budget"
        if why is None:
            assert rt.recorder is not None
            rt.recorder.save(stage)
            manifest = Manifest(
                profile=settings.runtime.profile,
                limit=options.limit,
                hotel=options.hotel,
                seeds=seeds,
                decisions=summary.decisions,
            )
            (stage / MANIFEST).write_text(manifest.model_dump_json(indent=2) + "\n")
            directory.mkdir(parents=True, exist_ok=True)
            for old in directory.glob("*.json"):
                old.unlink()
            for new in stage.glob("*.json"):
                shutil.move(new, directory / new.name)
    engine.dispose()
    return LiveRun(summary=summary, recorded=None if why else str(directory), not_recorded=why)


async def replay(settings: Settings, directory: Path = RECORDING) -> Replay:
    if not (directory / MANIFEST).is_file():
        raise ReplayError(f"no recording at {directory}: run live from fresh data first")
    manifest = Manifest.model_validate_json((directory / MANIFEST).read_text())
    if manifest.profile != settings.runtime.profile:
        raise ReplayError(
            f"recorded with profile {manifest.profile!r}: set NYCHOTELS_PROFILE to match"
        )
    with ephemeral_database(settings.runtime.db_url(DbRole.OWNER)) as engine:
        _seed(engine, manifest)
        with engine.connect() as raw:
            log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
            async with runtime(
                settings, Mode.REPLAY, log_conn, directory=directory, adopt=True
            ) as rt:
                summary = await orchestrator(settings, engine, rt).run(
                    RunOptions(
                        limit=manifest.limit, hotel=manifest.hotel, skip_backoff=True, replay=True
                    )
                )
    return Replay(summary=summary, differences=differences(manifest.decisions, summary.decisions))


async def run_free_steps(
    settings: Settings, engine: Engine, slugs: Sequence[str], runners: Runners
) -> RunSummary:
    """The free after-publish passes for `slugs` (a review just published them). No model call."""
    with engine.connect() as raw:
        log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        async with runtime(settings, Mode.LIVE, log_conn) as rt:
            orch = replace(orchestrator(settings, engine, rt), runners=runners)
            options = RunOptions(free_only=True, slugs=frozenset(slugs))
            return await _run_with_airports(orch, settings, options)


async def refresh_live(settings: Settings, options: RefreshOptions) -> RefreshSummary:
    """`hotels refresh` (spec 13) against the configured database. Not recorded."""
    engine = make_engine(settings.runtime.db_url(DbRole.OWNER))
    try:
        with engine.connect() as raw:
            log_conn = raw.execution_options(isolation_level="AUTOCOMMIT")
            async with runtime(settings, Mode.LIVE, log_conn) as rt:
                orch = orchestrator(settings, engine, rt)
                return await Refresher(orch).run(options)
    finally:
        engine.dispose()


def differences(recorded: list[HotelDecision], replayed: list[HotelDecision]) -> list[str]:
    before = {d.slug: d for d in recorded}
    after = {d.slug: d for d in replayed}
    out: list[str] = []
    for slug in sorted(before.keys() | after.keys()):
        a, b = before.get(slug), after.get(slug)
        if a is None or b is None:
            out.append(f"{slug}: decided only in the {'replay' if a is None else 'recording'}")
        elif a != b:
            changed = [k for k in HotelDecision.model_fields if getattr(a, k) != getattr(b, k)]
            out.append(f"{slug}: differs in {', '.join(changed)}")
    return out


def _seed(engine: Engine, manifest: Manifest) -> None:
    with engine.begin() as conn:
        seed_neighborhoods(conn)
        hotels = HotelRepo(conn)
        for item in sorted(manifest.seeds, key=lambda s: s.slug):
            ref = hotels.add_seeded(item.seed)
            if ref.slug != item.slug:
                raise ReplayError(f"seed {item.slug!r} came back as {ref.slug!r}")
