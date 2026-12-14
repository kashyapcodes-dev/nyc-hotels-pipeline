"""Refresh keeps its per-task rejection counts when the budget stops it mid-hotel."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any, cast

import pytest

from nychotels.domain.models import AgentRole
from nychotels.domain.scope import Scope
from nychotels.evidence.record import Rejected
from nychotels.pipeline.refresh import Refresher
from nychotels.pipeline.roles import TaskOutcome
from nychotels.pipeline.run_report import RunState
from nychotels.pipeline.scheduler import Ran, StopReason, StopRun, TaskDriver


@dataclass(frozen=True)
class ScriptedDriver(TaskDriver):
    """`run_next` replays a script instead of touching the database."""

    script: list[Ran | StopReason | None] = None  # type: ignore[assignment]

    async def run_next(self, *_: Any, **__: Any) -> Ran | StopReason | None:  # type: ignore[override]
        return self.script.pop(0)


def test_refresh_counts_survive_a_mid_hotel_budget_stop() -> None:
    brand = Rejected.model_validate({"attribute": "brand_id", "reason": "unknown_brand"})
    ran = Ran(
        task=cast(Any, type("T", (), {"agent_role": AgentRole.EXPLORER})()),
        outcome=TaskOutcome(ok=True, rejections=[brand]),
    )
    driver = ScriptedDriver(
        cast(Any, None), cast(Any, None), cast(Any, None), cast(Any, None),
        script=[ran, ran, StopReason.BUDGET],
    )  # fmt: skip
    state = RunState(run_id=uuid.uuid4(), scope=Scope())
    with pytest.raises(StopRun):
        asyncio.run(Refresher(cast(Any, None))._drain(uuid.uuid4(), state, driver))  # pyright: ignore[reportPrivateUsage]
    assert state.report.unknown_brands == 2
