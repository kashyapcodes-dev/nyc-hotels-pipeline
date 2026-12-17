"""`hotels refresh` (spec 13): renew accepted claims of published hotels before they expire.

Reads `pipeline.v_queue_reverify` (accepted claims expiring within `[refresh] window_days`),
hotel by hotel in slug order, under the run budget, in one `pipeline_runs` row. Per hotel:

1. **Recheck.** Explorer and details claims: one `verifier` task in recheck mode over the
   accepted values (payload `refresh` with the claim ids); it looks for fresh evidence on a
   different domain and `record_check` writes new verifications. System fields (`geo`,
   `neighborhood_id`, station facts): one `system` task, a deterministic recompute and code
   cross-check. Local place claims (spec 15, `places`): one `places` task recomputes the
   selection from the stored extracts (skipped, with a note, unless they are fresh: run
   `hotels sources refresh-places` first); its new cross-checks renew the place's claims.
2. **Regather**, only for fields whose recheck found no support (`contradicts` or
   `insufficient`): `taskqueue.refresh` the owning role (`explorer` or `details`) for those
   fields, then a verifier for the new claims.
3. **Gate.** `gate.evaluate` renews what was supported: the TTL clock runs from the newest
   supporting verification, so `expires_at` moves. A regathered value that matches renews the
   field; a different one competes under the normal rules.

4. **Aspects** (spec 18): after the claim work, the free recompute of every published hotel's
   review aspects, then the aspects pass for hotels whose last succeeded `review` run started
   more than `[reviews] ttl_days - [refresh] window_days` ago (the same lead as claims), under
   the run budget. It never changes a hotel's status.

Refresh never sets the hotel status: tasks are queued with `taskqueue.refresh` (nothing
retired) and the gate defers the stale penalty for fields with a live refresh task. Only the
gate's own rules demote a hotel, once the refresh has finished and failed.

`force_expire` (hidden `--force-expire`, throwaway databases only) ages accepted claims into
the window so the real path runs in tests.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass

from pydantic import Field
from sqlalchemy import Engine

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import (
    AgentRole,
    Decision,
    HotelStatus,
    PlaceKind,
    RunTrigger,
    Verdict,
)
from nychotels.domain.roles import GATHERERS
from nychotels.domain.scope import Scope
from nychotels.harness.tracing import grouped, set_attrs, span
from nychotels.obs.logging import bound, get_logger
from nychotels.pipeline import gate
from nychotels.pipeline.aspects import AspectsReport
from nychotels.pipeline.orchestrator import Orchestrator
from nychotels.pipeline.passes import PASSES
from nychotels.pipeline.roles import TaskOutcome
from nychotels.pipeline.run_report import RunState
from nychotels.pipeline.scheduler import Ran, StopReason, StopRun, TaskDriver
from nychotels.pipeline.taskqueue import refresh
from nychotels.pipeline.worker import FATAL
from nychotels.settings import load_places
from nychotels.sources.places import SnapshotsMissing, find_snapshots
from nychotels.store.db import recover
from nychotels.store.evidence_repo import ClaimReader, ClaimWriter, VerificationRepo
from nychotels.store.hotel_repo import HotelRepo
from nychotels.store.pipeline_repo import PipelineRunRepo, QueueRepo, ReverifyRow

THROWAWAY_SUFFIXES = ("_e2e", "_test")

log = get_logger(__name__)


class RefreshOptions(FrozenModel):
    limit: int | None = None
    hotel: str | None = None  # slug
    skip_backoff: bool = False  # tests: nothing to wait for
    replay: bool = False  # tags the traces

    @property
    def scope(self) -> Scope:
        return Scope(hotel=self.hotel, limit=self.limit)


class HotelRefresh(FrozenModel):
    """One hotel's refresh, without page text."""

    slug: str
    rechecked: int  # agent claims re-checked by the verifier
    renewed: int  # expiring claims whose field now expires later
    regathered: list[str]  # fields sent back to their gatherer
    system: list[str]  # system fields recomputed
    places: list[str] = Field(default_factory=list[str])  # local-place fields recomputed
    notes: list[str] = Field(default_factory=list[str])
    decision: Decision | None
    status: HotelStatus


class RefreshSummary(FrozenModel):
    pipeline_run_id: uuid.UUID
    hotels: list[HotelRefresh] = Field(default_factory=list[HotelRefresh])
    cost_usd: float = 0.0
    budget_exhausted: bool = False
    unknown_brands: int = 0
    fee_shapes: dict[str, int] = Field(default_factory=dict[str, int])
    aspects: list[AspectsReport] = Field(default_factory=list[AspectsReport])  # spec 18
    aspects_recomputed: int = 0
    failed: dict[str, str] = Field(default_factory=dict[str, str])


@dataclass(frozen=True)
class Refresher:
    """Drives refresh with the orchestrator's engine, settings, runners and gate deps."""

    orch: Orchestrator

    @property
    def engine(self) -> Engine:
        return self.orch.engine

    async def run(self, options: RefreshOptions) -> RefreshSummary:
        window = self.orch.settings.refresh.window_days
        with self.engine.begin() as conn:
            if options.hotel is not None:
                HotelRepo(conn).get_by_slug(options.hotel)  # an unknown slug is an error
            due = QueueRepo(conn).reverify(window)
            run_id = PipelineRunRepo(conn).start(
                RunTrigger.MANUAL, self.orch.git_sha, {**self.orch.config(), "command": "refresh"}
            )
        by_hotel: dict[str, list[ReverifyRow]] = defaultdict(list)
        for row in due:
            by_hotel[row.slug].append(row)
        slugs = options.scope.apply(sorted(by_hotel), lambda s: s)
        state = RunState(run_id=run_id, scope=options.scope, replay=options.replay)
        driver = self.orch.driver(run_id, options.skip_backoff)
        done: list[HotelRefresh] = []
        exhausted = False
        mode = "replay" if options.replay else "live"
        with bound(pipeline_run_id=str(run_id)):
            log.info("refresh_started", hotels=len(slugs), window_days=window)
            for slug in slugs:
                with grouped(str(run_id), slug, [f"hotel:{slug}", mode, "refresh"]):
                    try:
                        done.append(await self._hotel(by_hotel[slug], state, driver))
                    except StopRun:
                        exhausted = True
                        driver.budget.warn()
                        break
                    except FATAL:
                        raise
                    except Exception as e:
                        recover(self.orch.log_conn)
                        state.report.failed[slug] = type(e).__name__
                        log.error("hotel_failed", slug=slug, error_type=type(e).__name__)
        with bound(pipeline_run_id=str(run_id)):
            if not exhausted:
                exhausted = await self._passes(state, driver)
        with self.engine.begin() as conn:
            runs = PipelineRunRepo(conn)
            runs.finish(run_id)
            cost = runs.spent_usd(run_id)
        log.info("refresh_finished", hotels=len(done), cost_usd=round(cost, 4))
        return RefreshSummary(
            pipeline_run_id=run_id,
            hotels=done,
            cost_usd=cost,
            budget_exhausted=exhausted,
            unknown_brands=state.report.unknown_brands,
            fee_shapes=state.report.fee_shapes,
            aspects=state.report.aspects,
            aspects_recomputed=state.report.aspects_recomputed,
            failed=state.report.failed,
        )

    # ----------------------------------------------------------------- passes
    async def _passes(self, state: RunState, driver: TaskDriver) -> bool:
        """The refreshable registry passes (spec 18: review aspects, `window_days` early) after
        the claim work. Returns whether the budget ran out. A failure is that hotel's only."""
        mode = "replay" if state.replay else "live"
        for p in PASSES:
            if not p.refreshable:
                continue
            await p.prepare(self.orch, state)
            for hotel in p.due(self.orch, state, refreshing=True):
                with grouped(
                    str(state.run_id), hotel.slug, [f"hotel:{hotel.slug}", mode, "refresh"]
                ):
                    try:
                        result = await p.run_hotel(self.orch, hotel, state, driver)
                    except FATAL:
                        raise
                    except Exception as e:
                        recover(self.orch.log_conn)
                        state.report.failed[hotel.slug] = type(e).__name__
                        log.error("hotel_failed", slug=hotel.slug, error_type=type(e).__name__)
                        continue
                    if isinstance(result, StopReason):
                        driver.budget.warn()
                        return True
        return False

    # ----------------------------------------------------------------- per hotel
    async def _hotel(
        self, rows: list[ReverifyRow], state: RunState, driver: TaskDriver
    ) -> HotelRefresh:
        hotel_id, slug = rows[0].hotel_id, rows[0].slug
        with span("refresh.hotel", hotel_id=str(hotel_id), slug=slug) as s:
            agent = [r for r in rows if r.owner_role in GATHERERS]
            local = [r for r in rows if _is_local_place(r)]
            system = sorted(
                {r.attribute for r in rows if r.owner_role is AgentRole.SYSTEM and r not in local}
            )
            notes: list[str] = []
            if local:
                missing = self._places_missing()
                if missing is not None:
                    notes.append("places: run hotels sources refresh-places (" + missing + ")")
                    local = []
            places = sorted({r.attribute for r in local})

            # 1. recheck: fresh evidence for the accepted values; system recompute
            recheck_runs: list[uuid.UUID] = []
            if agent:
                self._queue(
                    hotel_id,
                    AgentRole.VERIFIER,
                    [r.attribute for r in agent],
                    claim_ids=[r.claim_id for r in agent],
                    run_id=state.run_id,
                )
            if system:
                self._queue(hotel_id, AgentRole.SYSTEM, system, run_id=state.run_id)
            if places:
                self._queue(hotel_id, AgentRole.PLACES, places, run_id=state.run_id)
            for role, outcome in await self._drain(hotel_id, state, driver):
                if role is AgentRole.VERIFIER:
                    recheck_runs += outcome.run_ids

            # 2. regather what found no support
            with self.engine.begin() as conn:
                checks = VerificationRepo(conn).for_runs(recheck_runs) if recheck_runs else []
            supported = {c.claim_id for c in checks if c.verdict is Verdict.SUPPORTS}
            failing = [r for r in agent if r.claim_id not in supported]
            regathered = sorted({r.attribute for r in failing})
            for role in GATHERERS:
                attrs = [r.attribute for r in failing if r.owner_role is role]
                if attrs:
                    self._queue(hotel_id, role, attrs, run_id=state.run_id)
            if regathered:
                await self._drain(hotel_id, state, driver)
                with self.engine.begin() as conn:
                    unverified = QueueRepo(conn).needs_verification(hotel_id)
                if unverified:
                    self._queue(hotel_id, AgentRole.VERIFIER, regathered, run_id=state.run_id)
                    await self._drain(hotel_id, state, driver)

            # 3. the gate renews, replaces or (by its own rules) demotes
            result = gate.evaluate(hotel_id, self.orch.gate_deps(state.run_id))
            with self.engine.begin() as conn:
                claims = ClaimReader(conn)
                renewed = sum(
                    (
                        claims.accepted_expiry(r.entity_type, r.entity_id, r.attribute)
                        or r.expires_at
                    )
                    > r.expires_at
                    for r in rows
                )
                status = HotelRepo(conn).get(hotel_id).status
            set_attrs(
                s,
                rechecked=len(agent),
                renewed=renewed,
                regathered=",".join(regathered) or None,
                decision=result.decision.value,
            )
            log.info(
                "refresh_hotel_done",
                slug=slug,
                rechecked=len(agent),
                renewed=renewed,
                regathered=len(regathered),
                decision=result.decision.value,
            )
            return HotelRefresh(
                slug=slug,
                rechecked=len(agent),
                renewed=renewed,
                regathered=regathered,
                system=system,
                places=places,
                notes=notes,
                decision=result.decision,
                status=status,
            )

    def _places_missing(self) -> str | None:
        """Why the places pass cannot run (no fresh extracts), else None."""
        found = find_snapshots(
            self.orch.fetcher.store,
            self.orch.places_cfg or load_places(),
            self.orch.settings.places,
        )
        return found.problems[0] if isinstance(found, SnapshotsMissing) else None

    def _queue(
        self,
        hotel_id: uuid.UUID,
        role: AgentRole,
        attributes: list[str],
        *,
        claim_ids: list[uuid.UUID] | None = None,
        run_id: uuid.UUID,
    ) -> None:
        refresh(
            self.engine,
            hotel_id,
            role,
            attributes,
            claim_ids=claim_ids or (),
            pipeline_run_id=run_id,
        )

    async def _drain(
        self, hotel_id: uuid.UUID, state: RunState, driver: TaskDriver
    ) -> list[tuple[AgentRole, TaskOutcome]]:
        """Run this hotel's live tasks to the end (retries included), in role order."""
        out: list[tuple[AgentRole, TaskOutcome]] = []

        def on_ran(ran: Ran) -> None:  # counted per task, so a budget stop keeps them
            state.report.record_rejections(ran.outcome)
            out.append((ran.task.agent_role, ran.outcome))

        await driver.drain(hotel_id, state.run_id, on_ran)
        return out


def _is_local_place(row: ReverifyRow) -> bool:
    """A claim of the `places` role, or `walk_minutes` of a place that is not a subway station."""
    return row.owner_role is AgentRole.PLACES or (
        row.place_kind is not None and row.place_kind is not PlaceKind.SUBWAY_STATION
    )


class NotThrowawayError(RuntimeError):
    """`--force-expire` was pointed at a database that is not a throwaway one."""


def force_expire(engine: Engine, attributes: list[str], hotel: str | None = None) -> int:
    """Age the named accepted claims into the refresh window (test-only, spec 13). Refuses
    unless the database name ends in `_e2e` or `_test`."""
    name = engine.url.database or ""
    if not name.endswith(THROWAWAY_SUFFIXES):
        raise NotThrowawayError(
            f"--force-expire runs only on a throwaway database (*_e2e, *_test), not {name!r}"
        )
    with engine.begin() as conn:
        hotel_id = None if hotel is None else HotelRepo(conn).get_by_slug(hotel).id
        return ClaimWriter(conn).force_expire(attributes, hotel_id)
