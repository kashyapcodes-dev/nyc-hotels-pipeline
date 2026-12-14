"""One hotel through one slice of the pipeline, recorded or replayed (`hotels gather`, `verify`).

A live run records `var/cassettes-live/KIND/SLUG` (LLM cassette plus fetch log) and commits;
a replay reads that recording and the stored snapshots, offline, and rolls back. The caller
prints: `show` runs with the transaction still open, before the commit or rollback.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

from sqlalchemy import Connection

from nychotels.domain.roles import DbRole
from nychotels.harness.cassette import LIVE_CASSETTES
from nychotels.harness.llm_cli import cli_backend_selected
from nychotels.harness.tracing import span
from nychotels.pipeline.composition import Mode, runtime
from nychotels.pipeline.roles import RunnerContext, TaskOutcome
from nychotels.settings import Settings, load_neighborhoods
from nychotels.sources.fetch_log import FETCH_LOG
from nychotels.sources.snapshots import SnapshotStore
from nychotels.store.db import make_engine
from nychotels.store.hotel_repo import HotelRepo, HotelRow

type Outcomes = list[tuple[str, TaskOutcome]]
type Work = Callable[[RunnerContext, HotelRow], Awaitable[Outcomes]]
type Show = Callable[[Connection, SnapshotStore, HotelRow, Outcomes], None]


class NoRecording(RuntimeError):
    """`--replay` without a recording to replay."""


def require_recording(kind: str, slug: str) -> None:
    cassette_dir = LIVE_CASSETTES / kind / slug
    if not (cassette_dir / FETCH_LOG).is_file():
        raise NoRecording(f"no recording at {cassette_dir}: run live first")


async def recorded_run(
    settings: Settings, kind: str, slug: str, replay: bool, work: Work, show: Show
) -> Outcomes:
    cassette_dir = LIVE_CASSETTES / kind / slug
    if replay:
        require_recording(kind, slug)
    cassette_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.runtime.db_url(DbRole.OWNER))
    with (
        engine.connect() as conn,
        tempfile.TemporaryDirectory(dir=cassette_dir.parent) as stage,
    ):
        tx = conn.begin()
        hotel = HotelRepo(conn).get_by_slug(slug)
        mode = Mode.REPLAY if replay else (Mode.LIVE if cli_backend_selected() else Mode.RECORD)
        async with runtime(
            settings,
            mode,
            conn,
            directory=cassette_dir if replay else (None if mode is Mode.LIVE else Path(stage)),
        ) as rt:
            ctx = RunnerContext(
                conn=conn,
                settings=settings,
                neighborhoods=load_neighborhoods(),
                llm=rt.llm,
                fetcher=rt.fetcher,
                snapshots=rt.store,
            )
            with span("pipeline.hotel", hotel_id=str(hotel.id), replay=replay):
                results = await work(ctx, hotel)
        show(conn, rt.store, hotel, results)
        if replay:
            tx.rollback()
        else:
            tx.commit()
            if results[0][1].ok and rt.recorder is not None:  # keep the last good recording
                rt.recorder.save(Path(stage))
                for old in cassette_dir.glob("*.json"):
                    old.unlink()
                for new in Path(stage).glob("*.json"):
                    shutil.move(new, cassette_dir / new.name)
    return results
