"""The pipeline run, in code (architecture §7): turns the queue views into tasks, drains them
through the worker, runs the gate, then the registered passes (`passes.PASSES`), and sums up.
No agent decides what happens next.

One task at a time, hotel by hotel in slug order: explorer → system → details → verifier →
gate. A hotel waiting on a retry's backoff is set aside and resumed, in the same trace. Then the
passes, in registry order: room (spec 14), aspects (spec 18), summary (spec 09), places
(spec 15). Optional-field roles (`details`, `room`, `places`) also run on published hotels:
their verifier and gate steps run directly for those hotels, and the status changes only by the
gate's own rules. The budget (`[budgets] run_usd`, and with `--batch` the `[batches]` caps) is checked before each task; what is queued
then waits for the next run. `requeue` and `refresh` live in `taskqueue`.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from pydantic import JsonValue
from sqlalchemy import Connection, Engine

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import AgentRole, HotelStatus, RunTrigger, TaskStatus
from nychotels.domain.places import PlacesConfig
from nychotels.domain.roles import ROLE_ORDER
from nychotels.domain.scope import Scope
from nychotels.harness.llm import LLM
from nychotels.harness.tracing import grouped, resume, set_attrs, start_detached
from nychotels.obs.logging import bound, get_logger
from nychotels.pipeline import gate
from nychotels.pipeline.airports import Routing
from nychotels.pipeline.passes import PASSES, Pass, Step
from nychotels.pipeline.roles import RunnerContext
from nychotels.pipeline.run_report import RunState, RunSummary, hotel_decision
from nychotels.pipeline.scheduler import (
    BatchCaps,
    BudgetGuard,
    Done,
    GateMode,
    Ran,
    StopReason,
    TaskDriver,
    Wait,
)
from nychotels.pipeline.taskqueue import payload, refresh, requeue
from nychotels.pipeline.worker import FATAL, Runners, Worker, default_runners
from nychotels.settings import NeighborhoodConfig, Settings, SourcesConfig, load_places
from nychotels.sources.places import PlacesSnapshots, SnapshotsMissing, find_snapshots
from nychotels.sources.ports import FetchPort
from nychotels.sources.search import SearchProvider
from nychotels.store.db import recover
from nychotels.store.hotel_repo import HotelRepo, HotelRow
from nychotels.store.pipeline_repo import PipelineRunRepo, QueueRepo, QueueView, TaskRepo

# `requeue` and `refresh` are re-exported because docs/plan/00-architecture.md names them as
# `orchestrator.requeue` / `orchestrator.refresh`.
__all__ = ["Orchestrator", "RunOptions", "refresh", "requeue"]

log = get_logger(__name__)


class RunOptions(FrozenModel):
    limit: int | None = None
    hotel: str | None = None  # slug
    queued_only: bool = False  # only hotels with a queued or running task
    trigger: RunTrigger = RunTrigger.MANUAL
    skip_backoff: bool = False  # replay and tests: nothing to wait for
    replay: bool = False  # tags the traces
    free_only: bool = False  # only the free passes (places, airports): no LLM, no other role
    slugs: frozenset[str] | None = None  # only these hotels' passes (a review publish)
    seed_batch: str | None = None  # spec 23: only this batch's hotels; adds the batch/total caps

    @property
    def scope(self) -> Scope:
        return Scope(
            hotel=self.hotel, limit=self.limit, seed_batch=self.seed_batch, slugs=self.slugs
        )


@dataclass(frozen=True)
class Orchestrator:
    """`fetcher` must write its snapshots through `log_conn`, an autocommit connection."""

    engine: Engine
    log_conn: Connection
    settings: Settings
    sources: SourcesConfig
    neighborhoods: list[NeighborhoodConfig]
    llm: LLM
    fetcher: FetchPort
    search: SearchProvider | None = None
    runners: Runners = field(default_factory=default_runners)
    places_cfg: PlacesConfig | None = None  # config/places.yaml unless a test passes its own
    routing: Routing | None = None  # None: no airports pass (replay, refresh, most tests)
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    git_sha: str | None = None

    async def run(self, options: RunOptions) -> RunSummary:
        targets = [] if options.free_only else self._targets(options)
        with self.engine.begin() as conn:
            run_id = PipelineRunRepo(conn).start(options.trigger, self.git_sha, self.config())
        state = RunState(
            run_id=run_id,
            scope=options.scope,
            replay=options.replay,
            free_only=options.free_only,
        )
        driver = self.driver(run_id, options.skip_backoff, options.seed_batch)
        exhausted = False
        with bound(pipeline_run_id=str(run_id)):
            log.info("run_started", hotels=len(targets), profile=self.settings.runtime.profile)
            try:
                pending = targets
                while pending and not exhausted:
                    waiting: list[tuple[HotelRow, float]] = []
                    for hotel in pending:
                        result = await self._in_trace(
                            hotel, state, lambda h=hotel: self.advance(h, state, driver)
                        )
                        if isinstance(result, StopReason):
                            exhausted = True
                            driver.budget.warn()
                            break
                        if isinstance(result, Wait):
                            waiting.append((hotel, result.seconds))
                    pending = [h for h, _ in waiting]
                    if waiting and not exhausted:
                        delay = min(s for _, s in waiting)
                        log.info("waiting", seconds=round(delay), hotels=len(waiting))
                        await self.sleep(delay)
                for p in PASSES:
                    if (exhausted and not p.after_budget) or (options.free_only and not p.free):
                        continue
                    exhausted = await self._run_pass(p, state, driver) or exhausted
            finally:
                for run_span, hotel_span in state.spans.values():
                    hotel_span.end()
                    run_span.end()
            summary = self._summary(state, exhausted, driver.budget.stopped)
            log.info(
                "run_finished",
                published=summary.published,
                needs_review=summary.needs_review,
                rejected=summary.rejected,
                escalated=summary.escalated,
                cost_usd=round(summary.cost_usd, 4),
            )
        return summary

    # ----------------------------------------------------------------- per hotel
    async def _in_trace(
        self,
        hotel: HotelRow,
        state: RunState,
        step: Callable[[], Awaitable[Step]],
    ) -> Step:
        """`advance` inside this hotel's trace; a failure stays this hotel's. The run is the
        trace session, the slug the trace name."""
        mode = "replay" if state.replay else "live"
        with grouped(str(state.run_id), hotel.slug, [f"hotel:{hotel.slug}", mode]):
            return await self._traced(hotel, state, step)

    async def _traced(
        self,
        hotel: HotelRow,
        state: RunState,
        step: Callable[[], Awaitable[Step]],
    ) -> Step:
        if hotel.id not in state.spans:
            run_span = start_detached("pipeline.run", pipeline_run_id=str(state.run_id))
            hotel_span = start_detached(
                "pipeline.hotel", run_span, hotel_id=str(hotel.id), slug=hotel.slug
            )
            state.spans[hotel.id] = (run_span, hotel_span)
            state.report.traces[hotel.slug] = f"{run_span.get_span_context().trace_id:032x}"
        hotel_span = state.spans[hotel.id][1]
        with resume(hotel_span), bound(hotel_id=str(hotel.id)):
            try:
                return await step()
            except FATAL:
                raise
            except Exception as e:
                recover(self.log_conn)  # a dead session fails this hotel, not every later one
                state.report.failed[hotel.slug] = type(e).__name__
                set_attrs(hotel_span, outcome="failed", error_type=type(e).__name__)
                log.error("hotel_failed", slug=hotel.slug, error_type=type(e).__name__)
                return Done()

    async def advance(
        self, hotel: HotelRow, state: RunState, driver: TaskDriver, mode: GateMode = GateMode.FULL
    ) -> Step:
        """Do everything that can be done for one hotel right now. `GateMode.DIRECT`: an
        optional-field pass on a published hotel (rooms, places) gates once its own work is done,
        without waiting on other optional enrichment this run may never do."""
        direct = mode is not GateMode.FULL
        while True:
            step = await driver.run_next(hotel.id, state.run_id, mode)
            if isinstance(step, (Wait, StopReason)):
                return step
            if step is not None:
                self._count(step, state)
                state.report.record_rejections(step.outcome)
                continue
            role = (
                None  # the verifier and every other next task call a model
                if mode is GateMode.FREE
                else self._enqueue_next(hotel, state, verifier_only=direct)
            )
            if role is not None:
                continue
            with self.engine.begin() as conn:
                queue = QueueRepo(conn)
                ready = queue.ready_for_gate(hotel.id) or (
                    # a published hotel this run gathered optional facts for (spec 13)
                    any(h == hotel.id for h, _ in state.enqueued | state.report.succeeded)
                    and HotelRepo(conn).get(hotel.id).status is HotelStatus.PUBLISHED
                    and not queue.needs_verification(hotel.id)
                    and (direct or not queue.enrichment_roles(hotel.id))
                )
            if ready:
                self._gate(hotel, state)
            return Done()

    async def _run_pass(self, p: Pass, state: RunState, driver: TaskDriver) -> bool:
        """One registry pass over its due hotels, each in its own trace; True when the budget
        ran out. A pass that `retries_waits` waits out the shortest backoff and goes again."""
        await p.prepare(self, state)
        pending = p.due(self, state)
        while pending:
            waiting: list[tuple[HotelRow, float]] = []
            for hotel in pending:
                result = await self._in_trace(
                    hotel, state, lambda h=hotel: p.run_hotel(self, h, state, driver)
                )
                if isinstance(result, StopReason):
                    driver.budget.warn()
                    return True
                if isinstance(result, Wait):
                    waiting.append((hotel, result.seconds))
            pending = [h for h, _ in waiting] if p.retries_waits else []
            if pending:
                delay = min(s for _, s in waiting)
                log.info("waiting", seconds=round(delay), hotels=len(waiting))
                await self.sleep(delay)
        return False

    def due_hotels(
        self, view: QueueView, scope: Scope, *, days: int | None = None
    ) -> list[HotelRow]:
        """The hotels in a queue view, in slug order, narrowed by `scope`."""
        with self.engine.begin() as conn:
            due = QueueRepo(conn).hotels(view, days=days)
            return HotelRepo(conn).scoped(scope, only=due)

    def _enqueue_next(
        self, hotel: HotelRow, state: RunState, verifier_only: bool = False
    ) -> AgentRole | None:
        """Turn the queue views into this hotel's next task. `verifier_only`: an optional pass
        (rooms, places) queues the verifier for its claims and never other enrichment."""
        with self.engine.begin() as conn:
            queue = QueueRepo(conn)
            roles = [] if verifier_only else queue.enrichment_roles(hotel.id)
            if roles:
                role = min(roles, key=ROLE_ORDER.index)
            elif queue.needs_verification(hotel.id):
                role = AgentRole.VERIFIER
            else:
                return None
            if (hotel.id, role) in state.enqueued:
                log.warning("view_still_offers_finished_work", role=role.value)
                return None
            state.enqueued.add((hotel.id, role))
            hotels = HotelRepo(conn)
            if role is AgentRole.VERIFIER:
                hotels.mark_verifying(hotel.id)
            else:
                hotels.mark_enriching(hotel.id)
            TaskRepo(conn).enqueue(hotel.id, role, payload(conn, hotel, role), state.run_id)
        return role

    def gate_deps(self, run_id: uuid.UUID | None) -> gate.GateDeps:
        return gate.GateDeps(
            engine=self.engine,
            scoring=self.settings.scoring,
            sources=self.sources,
            neighborhoods=self.neighborhoods,
            pipeline_run_id=run_id,
            refresh_window_days=self.settings.refresh.window_days,
        )

    def _gate(self, hotel: HotelRow, state: RunState) -> None:
        result = gate.evaluate(hotel.id, self.gate_deps(state.run_id))
        state.report.decisions[hotel.slug] = hotel_decision(hotel.slug, result)
        log.info("gate_decided", decision=result.decision.value, confidence=result.confidence)

    # ----------------------------------------------------------------- helpers
    def _targets(self, options: RunOptions) -> list[HotelRow]:
        with self.engine.begin() as conn:
            hotels = HotelRepo(conn)
            if options.hotel is not None:
                hotels.get_by_slug(options.hotel)  # an unknown slug is an error
            rows = hotels.workable(queued_only=options.queued_only)
            if options.seed_batch is not None:
                in_batch = hotels.in_batch(options.seed_batch)
                rows = [h for h in rows if h.id in in_batch]
        return options.scope.apply(rows, lambda h: h.slug)

    def budget(self, seed_batch: str | None = None) -> BudgetGuard:
        """The run cap, plus the batch and total caps when the run is scoped to a batch."""
        caps = (
            None
            if seed_batch is None
            else BatchCaps(
                seed_batch, self.settings.batches.batch_usd, self.settings.batches.total_usd
            )
        )
        return BudgetGuard(self.engine, self.settings.budgets.run_usd, caps)

    def driver(
        self, run_id: uuid.UUID, skip_backoff: bool = False, seed_batch: str | None = None
    ) -> TaskDriver:
        worker = Worker(self.engine, self.runners, lambda conn: self.context(conn, run_id))
        return TaskDriver(self.engine, worker, self.budget(seed_batch), self.sleep, skip_backoff)

    def context(self, conn: Connection, run_id: uuid.UUID) -> RunnerContext:
        """What a task or pass works with; its log connection is live."""
        recover(self.log_conn)
        return RunnerContext(
            conn=conn,
            log_conn=self.log_conn,
            settings=self.settings,
            neighborhoods=self.neighborhoods,
            llm=self.llm,
            fetcher=self.fetcher,
            snapshots=self.fetcher.store,
            search=self.search,
            pipeline_run_id=run_id,
        )

    def places_snapshots(self) -> PlacesSnapshots | SnapshotsMissing:
        """The stored place extracts, read over the log connection."""
        recover(self.log_conn)
        return find_snapshots(
            self.fetcher.store, self.places_cfg or load_places(), self.settings.places
        )

    def config(self) -> dict[str, JsonValue]:
        return {
            "profile": self.settings.runtime.profile,
            "models": {
                role.value: f"{m.model}/{m.effort}" for role, m in self.settings.models.items()
            },
            "scoring_version": self.settings.scoring.scoring_version,
            "run_budget_usd": self.settings.budgets.run_usd,
        }

    def _count(self, ran: Ran, state: RunState) -> None:
        task = ran.task
        if ran.outcome.ok:
            state.report.succeeded.add((task.hotel_id, task.agent_role))
            return
        with self.engine.begin() as conn:
            if TaskRepo(conn).get(task.id).status is TaskStatus.ESCALATED:
                state.report.escalated += 1

    def _summary(
        self, state: RunState, exhausted: bool, stopped: StopReason | None = None
    ) -> RunSummary:
        with self.engine.begin() as conn:
            runs = PipelineRunRepo(conn)
            runs.finish(state.run_id)
            cost = runs.spent_usd(state.run_id)
        return state.report.summary(state.run_id, cost, exhausted, stopped)
