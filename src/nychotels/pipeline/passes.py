"""The passes that run after the per-hotel gather/verify loop, as one registry.

`PASSES` is the execution order of `hotels run`: room (spec 14), aspects (spec 18), summary
(spec 09), places (spec 15), airports (spec 16). It is the one list of after-publish steps: the
`free` ones (no model call) also run as soon as a review publishes a hotel. A `Pass` says which hotels are due (`due`), what to do once before
looking (`prepare`) and what to do for one hotel (`run_hotel`). `refreshable` passes also run in
`hotels refresh`, with `due(refreshing=True)`. A pass failure is that hotel's only: callers wrap
`run_hotel` in the hotel's trace and failure handling. The orchestrator owns the loop; nothing
here changes order, budget stops or gates.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Protocol

from sqlalchemy import Connection, Engine

from nychotels.domain.models import AgentRole
from nychotels.domain.places import PlacesConfig
from nychotels.domain.scope import Scope
from nychotels.obs.logging import get_logger
from nychotels.pipeline.airports import (
    ENGINES_DOWN,
    EnginesNotUp,
    HotelReport,
    Routing,
    check_engines,
    compute,
    current_feeds,
    stale_hotels,
)
from nychotels.pipeline.aspects import recompute_published, run_aspects
from nychotels.pipeline.roles import RunnerContext
from nychotels.pipeline.run_report import RunState
from nychotels.pipeline.scheduler import (
    BudgetGuard,
    Done,
    GateMode,
    StopReason,
    TaskDriver,
    Wait,
)
from nychotels.pipeline.summaries import run_summary
from nychotels.pipeline.taskqueue import enqueue_once
from nychotels.pipeline.worker import FATAL
from nychotels.settings import Settings, load_places
from nychotels.sources.places import SnapshotsMissing, find_snapshots
from nychotels.sources.ports import FetchPort
from nychotels.store.hotel_repo import HotelRepo, HotelRow
from nychotels.store.pipeline_repo import QueueRepo, QueueView

log = get_logger(__name__)

RECOMPUTE_KEY = "aspects recompute"  # `failed` key for the free recompute step (not a hotel)

Step = Wait | StopReason | Done


class PassHost(Protocol):
    """What a pass needs from the orchestrator (which satisfies it structurally)."""

    @property
    def engine(self) -> Engine: ...

    @property
    def settings(self) -> Settings: ...

    @property
    def fetcher(self) -> FetchPort: ...

    @property
    def places_cfg(self) -> PlacesConfig | None: ...

    @property
    def routing(self) -> Routing | None: ...

    @property
    def sleep(self) -> Callable[[float], Awaitable[None]]: ...

    def due_hotels(
        self, view: QueueView, scope: Scope, *, days: int | None = None
    ) -> list[HotelRow]: ...

    def budget(self) -> BudgetGuard: ...

    def context(self, conn: Connection, run_id: uuid.UUID) -> RunnerContext: ...

    async def advance(
        self, hotel: HotelRow, state: RunState, driver: TaskDriver, mode: GateMode = GateMode.FULL
    ) -> Step: ...


class Pass(Protocol):
    name: str
    refreshable: bool  # also runs in `hotels refresh`
    retries_waits: bool  # the orchestrator waits out a backoff and tries the hotel again
    free: bool  # no model call: also run when a review publishes
    after_budget: bool  # spends no budget: runs although the run cap stopped the others

    async def prepare(self, orch: PassHost, state: RunState) -> None:
        """Once, before `due` (a free step the pass wants every run)."""
        ...

    def due(self, orch: PassHost, state: RunState, *, refreshing: bool = False) -> list[HotelRow]:
        """The hotels this pass works, in slug order, narrowed by the scope."""
        ...

    async def run_hotel(
        self, orch: PassHost, hotel: HotelRow, state: RunState, driver: TaskDriver
    ) -> Step: ...


class _BasePass:
    """Defaults: nothing to prepare, `due` ignores `refreshing`."""

    refreshable = False
    retries_waits = False
    free = False
    after_budget = False

    async def prepare(self, orch: PassHost, state: RunState) -> None:
        return None


class RoomPass(_BasePass):
    """Room types for published hotels (spec 14): per hotel in `v_queue_room`, the room task,
    then the verifier for its claims, then the gate, run directly. The hotel stays
    `published`."""

    name = "room"
    retries_waits = True

    def due(self, orch: PassHost, state: RunState, *, refreshing: bool = False) -> list[HotelRow]:
        return orch.due_hotels(QueueView.ROOM, state.scope)

    async def run_hotel(
        self, orch: PassHost, hotel: HotelRow, state: RunState, driver: TaskDriver
    ) -> Step:
        """Queue this hotel's room task once, then let `advance` run it and what follows."""
        if (hotel.id, AgentRole.ROOM) not in state.enqueued:
            enqueue_once(orch.engine, hotel, AgentRole.ROOM, state.run_id, state.enqueued)
            # an earlier pass of this run may have used the verifier; the room claims need
            # their own check, and the guard against re-offered work must not skip it
            state.enqueued.discard((hotel.id, AgentRole.VERIFIER))
        return await orch.advance(hotel, state, driver, GateMode.DIRECT)


class AspectsPass(_BasePass):
    """Editorial review aspects for published hotels (spec 18): first the free recompute for
    every published hotel with observations or aspect rows (the window and un-publishing apply
    every run), then the paid pass for hotels in `v_queue_aspects` with no succeeded run or one
    older than `[reviews] ttl_days` (`hotels refresh`: `window_days` earlier). Run directly, not
    as tasks: no status change, no `state.enqueued` bookkeeping."""

    name = "aspects"
    refreshable = True

    async def prepare(self, orch: PassHost, state: RunState) -> None:
        try:  # a database error here is reported, never fails the run
            state.report.aspects_recomputed = len(recompute_published(orch.engine, orch.settings))
        except FATAL:
            raise
        except Exception as e:
            state.report.failed[RECOMPUTE_KEY] = type(e).__name__
            log.error("aspects_recompute_failed", error_type=type(e).__name__)

    def due(self, orch: PassHost, state: RunState, *, refreshing: bool = False) -> list[HotelRow]:
        settings = orch.settings
        days = settings.reviews.ttl_days
        if refreshing:  # the same lead as claims
            days = max(1, settings.reviews.ttl_days - settings.refresh.window_days)
        return orch.due_hotels(QueueView.ASPECTS, state.scope, days=days)

    async def run_hotel(
        self, orch: PassHost, hotel: HotelRow, state: RunState, driver: TaskDriver
    ) -> Step:
        if (stop := driver.budget.exhausted(state.run_id)) is not None:
            return stop
        with orch.engine.connect() as conn:
            report = await run_aspects(hotel, orch.context(conn, state.run_id))
            conn.commit()
        state.report.aspects.append(report)
        log.info(
            "aspects_done",
            pages=report.pages,
            observations=report.observations,
            dropped_quotes=report.dropped_quotes,
            themes_shown=report.themes_shown,
            cost_usd=round(report.cost_usd, 4),
            error=report.error is not None,
        )
        return Done()


class SummaryPass(_BasePass):
    """Drain `v_queue_summary` after the gate (spec 09). Publishing never waits on it."""

    name = "summary"

    def due(self, orch: PassHost, state: RunState, *, refreshing: bool = False) -> list[HotelRow]:
        return orch.due_hotels(
            QueueView.SUMMARY, state.scope, days=orch.settings.reviews.window_days
        )

    async def run_hotel(
        self, orch: PassHost, hotel: HotelRow, state: RunState, driver: TaskDriver
    ) -> Step:
        if (stop := driver.budget.exhausted(state.run_id)) is not None:
            return stop
        with orch.engine.connect() as conn:
            report = await run_summary(hotel, orch.context(conn, state.run_id))
            conn.commit()
        state.report.summaries.append(report)
        log.info(
            "summary_done",
            published=report.published,
            statements=len(report.statements),
            cost_usd=round(report.cost_usd, 4),
        )
        return Done()


def _places_left(state: RunState, slug: str, why: str) -> None:
    note = f"places: {slug} {why}, a later `hotels run` does it"
    before = state.report.places_note
    state.report.places_note = f"{before}; {note}" if before else note


class PlacesPass(_BasePass):
    """Local places for published hotels (spec 15): per hotel in `v_queue_places`, the places
    task, then the gate, run directly. Needs fresh extracts from `hotels sources
    refresh-places`; without them `due` is empty and the report carries a note."""

    name = "places"
    free = True
    # a retry's backoff is waited out in `run_hotel`: places run last, so retries_waits stays False

    def due(self, orch: PassHost, state: RunState, *, refreshing: bool = False) -> list[HotelRow]:
        """Due hotels; without fresh extracts, none, and `report.places_note` says why (the one
        side effect of a `due`)."""
        hotels = orch.due_hotels(QueueView.PLACES, state.scope)
        if not hotels:
            return []
        found = find_snapshots(
            orch.fetcher.store, orch.places_cfg or load_places(), orch.settings.places
        )
        if isinstance(found, SnapshotsMissing):
            state.report.places_note = (
                "places: run hotels sources refresh-places (" + found.problems[0] + ")"
            )
            log.warning("places_skipped", reason=found.problems[0])
            return []
        if not state.free_only:
            return hotels
        # no verifier here, so the gate could not run after the places task: it would succeed,
        # publish nothing and not be due again. Leave such a hotel to a full run.
        with orch.engine.connect() as conn:
            waiting = {h.id for h in hotels if QueueRepo(conn).needs_verification(h.id)}
        for h in hotels:
            if h.id in waiting:
                _places_left(state, h.slug, "claims await verification")
        return [h for h in hotels if h.id not in waiting]

    async def run_hotel(
        self, orch: PassHost, hotel: HotelRow, state: RunState, driver: TaskDriver
    ) -> Step:
        """Queue this hotel's places task once, then let `advance` run it and the gate."""
        mode = GateMode.FREE if state.free_only else GateMode.DIRECT
        enqueue_once(orch.engine, hotel, AgentRole.PLACES, state.run_id, state.enqueued)
        result = await orch.advance(hotel, state, driver, mode)
        # a review request (`scope.slugs`) never waits out a backoff or another run's lease
        if isinstance(result, Wait) and state.scope.slugs is None:
            await orch.sleep(result.seconds)
            result = await orch.advance(hotel, state, driver, mode)
        if state.free_only and (hotel.id, AgentRole.PLACES) not in state.report.succeeded:
            _places_left(state, hotel.slug, "not done")
        return result


class AirportsPass(_BasePass):
    """Airport times (spec 16) for published hotels whose rows are stale: code, two local routing
    engines, no task, claim or gate. Never fails a run; with an engine down, the report says how
    many hotels are waiting."""

    name = "airports"
    free = True
    after_budget = True

    def due(self, orch: PassHost, state: RunState, *, refreshing: bool = False) -> list[HotelRow]:
        """Every stale hotel, whatever the run's `--hotel`/`--limit` (spec 16: `compute
        --stale`); only `scope.slugs` narrows it, to the hotels a review just published."""
        routing = orch.routing
        if routing is None or state.replay:
            return []
        try:
            stale = stale_hotels(orch.engine, routing.feeds_dir)
            if not stale:
                return []
            try:
                check_engines(routing.engines)
            except EnginesNotUp:
                state.report.airports_note = (
                    f"{len(stale)} published hotels need `hotels airports compute`"
                )
                return []
            if current_feeds(routing.feeds_dir) is None:
                state.report.airports_note = f"airports step skipped: {ENGINES_DOWN}"
                return []
            with orch.engine.connect() as conn:
                return HotelRepo(conn).scoped(Scope(slugs=state.scope.slugs), only=stale)
        except Exception as e:  # the pass must never fail the run
            state.report.airports_note = f"airports step skipped: {type(e).__name__}"
            return []

    async def run_hotel(
        self, orch: PassHost, hotel: HotelRow, state: RunState, driver: TaskDriver
    ) -> Step:
        routing = orch.routing
        assert routing is not None  # `due` returned this hotel
        try:
            out = compute(
                orch.engine,
                routing.engines,
                routing.cfg,
                slug=hotel.slug,
                feeds_dir=routing.feeds_dir,
                check=False,
            )
            state.report.airports.extend(out.hotels)
        except Exception as e:  # reported; never a failed hotel or a changed exit code
            state.report.airports.append(HotelReport(slug=hotel.slug, error=type(e).__name__))
        return Done()


PASSES: tuple[Pass, ...] = (
    RoomPass(),
    AspectsPass(),
    SummaryPass(),
    PlacesPass(),
    AirportsPass(),
)
