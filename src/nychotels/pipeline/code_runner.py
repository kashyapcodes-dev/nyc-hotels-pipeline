"""Template for the deterministic (`model = 'none'`) role runners: `system` and `places`.

`CodeRunner.run` owns the run-row lifecycle both used to copy: open an `agent_runs` row, build
the `ClaimTally`, call the subclass's `step`, close the row `failed` (and re-raise) on an
exception, else `succeeded`/`failed` with the tally as output summary, then return the
`TaskOutcome`. A subclass sets `role`, `version`, `retryable_failure` and writes `step`.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import ClassVar

from nychotels.domain.models import AgentRole, AgentRunEnd, AgentRunStart, RunStatus
from nychotels.harness.agent import NO_TRACE
from nychotels.harness.tracing import current_span_id, current_trace_id, set_attrs, span
from nychotels.pipeline.claim_tally import ClaimTally
from nychotels.pipeline.roles import RunnerContext, TaskInput, TaskOutcome


class CodeRunner(ABC):
    """A role that runs code, not a model: subclasses set the three class vars and write `step`."""

    role: ClassVar[AgentRole]
    version: ClassVar[str]  # the run row's `agent_version`
    retryable_failure: ClassVar[bool]  # may the worker retry a failed outcome

    async def run(self, task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        with span(f"task.{self.role}", hotel_id=str(task.hotel_id)) as s:
            runs = ctx.run_log()
            run_id = runs.start(
                AgentRunStart(
                    agent_role=self.role,
                    agent_version=self.version,
                    prompt_version="none",
                    model="none",
                    trace_id=current_trace_id() or NO_TRACE,
                    span_id=current_span_id(),
                    pipeline_run_id=ctx.pipeline_run_id,
                    task_id=task.task_id,
                    hotel_id=task.hotel_id,
                )
            )
            tally = ClaimTally(ctx.recorder(), run_id=run_id)
            try:
                error = await self.step(task, ctx, tally)
            except BaseException as e:
                runs.finish(
                    run_id,
                    AgentRunEnd(status=RunStatus.FAILED, error=f"{type(e).__name__}: {e}"),
                )
                raise
            status = RunStatus.FAILED if error else RunStatus.SUCCEEDED
            runs.finish(
                run_id, AgentRunEnd(status=status, error=error, output_summary=tally.summary())
            )
            set_attrs(s, outcome="failed" if error else "ok", **self.span_attrs(tally))
            return TaskOutcome(
                ok=error is None,
                retryable=error is not None and self.retryable_failure,
                error=error,
                claims_written=tally.written,
                rejections=tally.rejections,
                verdicts=dict(tally.verdicts),
                notes=tally.notes,
                run_ids=[run_id],
                trace_id=current_trace_id(),
            )

    @abstractmethod
    async def step(self, task: TaskInput, ctx: RunnerContext, t: ClaimTally) -> str | None:
        """Do the role's work, recording through `t`. An error string fails the run (a
        missing fact is only a note); `t.extra` is added to the run row's summary."""

    def span_attrs(self, tally: ClaimTally) -> dict[str, str | int | None]:
        return {"claims_written": tally.written, "claims_rejected": len(tally.rejections)}
