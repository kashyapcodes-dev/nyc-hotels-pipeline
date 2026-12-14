"""Scheduling shared by `hotels run` and `hotels refresh`: the budget check, and the one loop
that runs a hotel's live tasks (claim, backoff, count).

`BudgetGuard` is the only place that compares a run's spend with `[budgets] run_usd` and logs
`budget_spent`. `TaskDriver` runs a hotel's next live task through the worker (`run_next`, used
by the orchestrator's per-hotel loop) or all of them to the end (`drain`, used by refresh).
`GateMode` says which tasks a hotel's loop works and when it gates. Which hotels and passes
exist is the callers' business; nothing here knows a pass.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum, StrEnum

from sqlalchemy import Engine

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import AgentRole, TaskStatus
from nychotels.domain.roles import OPTIONAL_PASS_ROLES, ROLE_ORDER
from nychotels.obs.logging import get_logger
from nychotels.pipeline.roles import TaskOutcome
from nychotels.pipeline.worker import Worker
from nychotels.store.pipeline_repo import PipelineRunRepo, TaskRepo, TaskRow

log = get_logger(__name__)


class StopReason(StrEnum):
    """Why a run stops early; what is queued then waits for the next run."""

    BUDGET = "budget"  # the per-run cap (`[budgets] run_usd`)
    BATCH_BUDGET = "batch budget"  # spec 23: `[batches] batch_usd`, the batch's ledger
    TOTAL_BUDGET = "total budget"  # spec 23: `[batches] total_usd`, b1..b4 summed


class StopRun(Exception):
    """Raised by `TaskDriver.drain` when the run must stop."""

    def __init__(self, reason: StopReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


LEDGER_BATCHES = ("b1", "b2", "b3", "b4")  # the batches `[batches] total_usd` sums (spec 23)


@dataclass(frozen=True)
class BatchCaps:
    """`hotels run --batch`: the batch's cap and the total over `LEDGER_BATCHES`."""

    batch: str
    batch_usd: float
    total_usd: float


class BudgetGuard:
    """The run budget (`[budgets] run_usd`) and, for `--batch`, the batch and total caps
    (`[batches]`, spend from `ops.v_batch_spend`), checked before each task or paid step. The
    effective cap is the min of run, batch-remaining and total-remaining: the first one at zero
    stops the run and is kept in `stopped`. The only place that logs `budget_spent`."""

    def __init__(self, engine: Engine, run_usd: float, caps: BatchCaps | None = None) -> None:
        self.engine = engine
        self.run_usd = run_usd
        self.caps = caps
        self.stopped: StopReason | None = None

    def exhausted(self, run_id: uuid.UUID) -> StopReason | None:
        with self.engine.begin() as conn:
            repo = PipelineRunRepo(conn)
            reason = StopReason.BUDGET if repo.spent_usd(run_id) >= self.run_usd else None
            if reason is None and self.caps is not None:
                ledger = repo.batch_spend()
                if ledger.get(self.caps.batch, 0.0) >= self.caps.batch_usd:
                    reason = StopReason.BATCH_BUDGET
                elif sum(ledger.get(b, 0.0) for b in LEDGER_BATCHES) >= self.caps.total_usd:
                    reason = StopReason.TOTAL_BUDGET
        self.stopped = reason or self.stopped
        return reason

    def warn(self) -> None:
        log.warning("budget_spent", limit_usd=self.run_usd, stopped_by=str(self.stopped))


class GateMode(Enum):
    """How a hotel's loop works its tasks and when it gates."""

    FULL = "full"  # main loop: every role; gate once all enrichment is done
    DIRECT = "direct"  # optional pass on a published hotel: own task + verifier, gate when done
    FREE = "free"  # free passes only (no model call): the places task alone, then the gate

    @property
    def roles(self) -> frozenset[AgentRole] | None:
        if self is GateMode.FREE:
            return frozenset({AgentRole.PLACES})
        return OPTIONAL_PASS_ROLES if self is GateMode.DIRECT else None


class Wait(FrozenModel):
    """A task is in backoff or leased elsewhere: try again in `seconds`."""

    seconds: float


class Done(FrozenModel):
    """A hotel's step has nothing left to do (or failed): move on to the next hotel."""


@dataclass(frozen=True)
class Ran:
    task: TaskRow
    outcome: TaskOutcome


@dataclass(frozen=True)
class TaskDriver:
    engine: Engine
    worker: Worker
    budget: BudgetGuard
    sleep: Callable[[float], Awaitable[None]]
    skip_backoff: bool = False  # replay and tests: nothing to wait for

    async def run_next(
        self, hotel_id: uuid.UUID, run_id: uuid.UUID, mode: GateMode = GateMode.FULL
    ) -> Ran | Wait | StopReason | None:
        """Run this hotel's next live task (in role order). None: nothing live. A stop reason
        (nothing run) when the budget is spent; `Wait` when the task could not be claimed."""
        with self.engine.begin() as conn:
            live = TaskRepo(conn).live_for(hotel_id)
        roles = mode.roles
        if roles is not None:
            live = [t for t in live if t.agent_role in roles]
        if not live:
            return None
        task = min(live, key=lambda t: ROLE_ORDER.index(t.agent_role))
        if (stop := self.budget.exhausted(run_id)) is not None:
            return stop
        if self.skip_backoff:
            with self.engine.begin() as conn:
                TaskRepo(conn).make_ready(hotel_id)
        outcome = await self.worker.run_next(task.agent_role, hotel_id)
        if outcome is None:
            return Wait(seconds=self.delay(task.id))
        return Ran(task, outcome)

    async def drain(
        self,
        hotel_id: uuid.UUID,
        run_id: uuid.UUID,
        on_ran: Callable[[Ran], None] = lambda _: None,
    ) -> None:
        """Run this hotel's live tasks to the end (retries included), waiting out backoff;
        `on_ran` after each task. Raises `StopRun` when the budget is spent (the tasks already
        run were reported)."""
        while True:
            step = await self.run_next(hotel_id, run_id)
            if step is None:
                return
            if isinstance(step, StopReason):
                raise StopRun(step)
            if isinstance(step, Wait):
                await self.sleep(step.seconds)
                continue
            on_ran(step)

    def delay(self, task_id: uuid.UUID) -> float:
        """Seconds until a task that could not be claimed becomes claimable."""
        with self.engine.begin() as conn:
            tasks = TaskRepo(conn)
            task, now = tasks.get(task_id), tasks.now()
        until = task.lease_expires_at if task.status is TaskStatus.RUNNING else task.run_after
        return max(1.0, ((until or now) - now).total_seconds() + 0.5)
