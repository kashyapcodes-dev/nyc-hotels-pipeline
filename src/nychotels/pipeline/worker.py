"""Runs one queued task through its role's `RoleRunner` (architecture §7). Branches on
nothing but the role lookup.

Transactions: claiming commits on its own (a crash leaves a `running` task whose lease
expires); the runner's claims and verifications share one transaction with
`complete_task` / `fail_task`. Run rows and snapshots go to `ctx.log_conn` (autocommit).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping

import anthropic
from sqlalchemy import Connection, Engine

from nychotels.audit.context import set_context
from nychotels.domain.models import AgentRole, TaskStatus
from nychotels.domain.roles import ROLE_ORDER
from nychotels.harness.cassette import CassetteMiss
from nychotels.harness.llm_cli import UsageLimitError
from nychotels.harness.tracing import current_trace_id
from nychotels.obs.logging import get_logger
from nychotels.pipeline.places_step import PlacesRunner
from nychotels.pipeline.roles import (
    DetailsRunner,
    ExplorerRunner,
    RoleRunner,
    RoomRunner,
    RunnerContext,
    TaskInput,
    TaskOutcome,
    VerifierRunner,
)
from nychotels.pipeline.system_step import SystemRunner
from nychotels.sources.fetch_log import FetchMiss
from nychotels.store.db import recover
from nychotels.store.pipeline_repo import TaskRepo, TaskRow

# every task would fail the same way: give the task back and stop the run
FATAL = (
    anthropic.AuthenticationError,
    anthropic.PermissionDeniedError,
    CassetteMiss,
    FetchMiss,
    UsageLimitError,
)
MAX_ERROR_CHARS = 300

type Runners = Mapping[AgentRole, RoleRunner]
type ContextFactory = Callable[[Connection], RunnerContext]  # takes the task's connection

log = get_logger(__name__)


_RUNNER_FACTORIES: dict[AgentRole, Callable[[], RoleRunner]] = {
    AgentRole.EXPLORER: ExplorerRunner,
    AgentRole.SYSTEM: SystemRunner,
    AgentRole.DETAILS: DetailsRunner,
    AgentRole.ROOM: RoomRunner,
    AgentRole.PLACES: PlacesRunner,
    AgentRole.VERIFIER: VerifierRunner,
}


def default_runners() -> dict[AgentRole, RoleRunner]:
    """One runner per role of the registry (`domain/roles.py`) that has one."""
    return {role: _RUNNER_FACTORIES[role]() for role in ROLE_ORDER}


class Worker:
    def __init__(
        self,
        engine: Engine,
        runners: Runners,
        context: ContextFactory,
        name: str = "local",
    ) -> None:
        self.engine = engine
        self.runners = runners
        self.context = context
        self.name = name

    async def run_next(self, role: AgentRole, hotel_id: uuid.UUID) -> TaskOutcome | None:
        """Claim and run this hotel's queued `role` task; None when it cannot be claimed
        yet (backoff, or another worker's live lease)."""
        with self.engine.begin() as conn:
            tasks = TaskRepo(conn)
            task_id = tasks.claim(role, self.name, hotel_id)
            if task_id is None:
                return None
            task = tasks.get(task_id)
        return await self._run(task)

    async def _run(self, task: TaskRow) -> TaskOutcome:
        task_input = TaskInput(
            hotel_id=task.hotel_id,
            agent_role=task.agent_role,
            task_id=task.id,
            payload=task.payload,
        )
        with self.engine.connect() as conn:
            set_context(conn, actor="worker", trace_id=current_trace_id())
            ctx = self.context(conn)
            try:
                outcome = await self.runners[task.agent_role].run(task_input, ctx)
                tasks = TaskRepo(conn)
                if outcome.ok:
                    tasks.complete(task.id)
                    status = TaskStatus.SUCCEEDED
                else:
                    status = tasks.fail(task.id, (outcome.error or "failed")[:MAX_ERROR_CHARS])
                conn.commit()
            except FATAL:
                conn.rollback()
                with self.engine.begin() as other:
                    TaskRepo(other).release(task.id)
                raise
            except Exception as e:  # one hotel's failure never fails the run
                conn.rollback()
                if ctx.log_conn is not None:  # a dead session must not fail every later task
                    recover(ctx.log_conn)
                error = f"{type(e).__name__}: {e}"[:MAX_ERROR_CHARS]
                with self.engine.begin() as other:
                    status = TaskRepo(other).fail(task.id, error)
                outcome = TaskOutcome(ok=False, retryable=True, error=error)
                log.error("task_crashed", role=task.agent_role.value, error_type=type(e).__name__)
        # counts and statuses only: error text can quote page content
        log.info(
            "task_finished",
            role=task.agent_role.value,
            status=status.value,
            attempt=task.attempts,
            claims_written=outcome.claims_written,
            claims_rejected=outcome.claims_rejected,
            cost_usd=round(outcome.cost_usd, 6),
        )
        return outcome
