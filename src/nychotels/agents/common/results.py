"""Shared result types of the agents: one run's cost and the findings of a gather.

`RunCost` is one agent run (scout or extractor) as the pipeline records it; `run_cost()` builds
it from an agent result. `CostedResult` gives every result that lists its runs one `cost_usd`.
`Finding` and `GatherResult` are the explorer's and details agent's output: findings only,
nothing validated or written here (`evidence/record.py` does that).
"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, Field

from nychotels.domain.base import FrozenModel
from nychotels.harness.agent import Failed, FailureKind, Ok


class RunCost(FrozenModel):
    agent: str
    run_id: uuid.UUID
    trace_id: str
    cost_usd: float
    failure: FailureKind | None = None


def run_cost[T: BaseModel](name: str, result: Ok[T] | Failed) -> RunCost:
    return RunCost(
        agent=name,
        run_id=result.run_id,
        trace_id=result.trace_id,
        cost_usd=result.cost_usd,
        failure=result.kind if isinstance(result, Failed) else None,
    )


class CostedResult(FrozenModel):
    """A result that lists the agent runs behind it."""

    runs: list[RunCost]

    @property
    def cost_usd(self) -> float:
        return sum(r.cost_usd for r in self.runs)


class Finding(FrozenModel):
    """One value a page stated, with its quote and provenance. Not yet a claim."""

    attribute: str
    value: str
    evidence_quote: str
    snapshot_id: int
    url: str
    agent_run_id: uuid.UUID  # the extractor run that read the page


class GatherResult(CostedResult):
    findings: list[Finding]
    not_found: list[str]  # fields no page stated
    pages: int
    notes: list[str] = Field(default_factory=list[str])
    failure: str | None = None  # set when the scout failed: retry the task
