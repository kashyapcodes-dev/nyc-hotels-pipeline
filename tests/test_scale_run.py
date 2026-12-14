"""Spec 23: `hotels run --batch` scoping and the batch/total caps through the orchestrator,
with the small fake runners of test_orchestrator (no model, no network)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import db_url_for_tests, recreate_database
from sqlalchemy import Engine, text
from test_orchestrator import (
    Fake,
    add_batch_hotel,
    fakes,
    rows,
    run_pipeline,
    tasks,
)

from nychotels.domain.models import AgentRole
from nychotels.pipeline.orchestrator import RunOptions
from nychotels.pipeline.roles import RunnerContext, TaskInput, TaskOutcome
from nychotels.settings import Settings, load_settings
from nychotels.store.db import init_db


@pytest.fixture
def engine_batch() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_scale_run"))
    init_db(eng)
    yield eng
    eng.dispose()


def capped(batch_usd: float, total_usd: float = 220.0) -> Settings:
    s = load_settings()
    return s.model_copy(
        update={
            "batches": s.batches.model_copy(update={"batch_usd": batch_usd, "total_usd": total_usd})
        }
    )


def costly(usd: float):
    """An explorer that records an agent run costing `usd` for its hotel."""

    async def act(task: TaskInput, ctx: RunnerContext) -> TaskOutcome:
        assert ctx.log_conn is not None
        ctx.log_conn.execute(
            text(
                "INSERT INTO pipeline.agent_runs (agent_role, agent_version, prompt_version, model,"
                " trace_id, hotel_id, cost_usd) VALUES ('explorer', 't', 't', 'none', repeat('0', 32), :h, :c)"
            ),
            {"h": task.hotel_id, "c": usd},
        )
        return TaskOutcome(ok=True)

    return act


def test_batch_selects_only_that_batchs_hotels(engine_batch: Engine, tmp_path: Path) -> None:
    add_batch_hotel(engine_batch, "Alpha Hall", "b1")
    add_batch_hotel(engine_batch, "Beta House", "b2")
    runners = fakes()
    run_pipeline(
        engine_batch, tmp_path, runners, options=RunOptions(skip_backoff=True, seed_batch="b2")
    )
    explorer = runners[AgentRole.EXPLORER]
    assert isinstance(explorer, Fake) and len(explorer.calls) == 1
    assert rows(
        engine_batch,
        "SELECT h.seed_batch FROM pipeline.tasks t JOIN core.hotels h ON h.id = t.hotel_id",
    ) == [("b2",)] * len(tasks(engine_batch))


def test_batch_cap_stops_and_leaves_the_rest_queued(engine_batch: Engine, tmp_path: Path) -> None:
    for name in ("Alpha Hall", "Beta House", "Gamma Inn"):
        add_batch_hotel(engine_batch, name, "b1")
    summary = run_pipeline(
        engine_batch,
        tmp_path,
        fakes(explorer=costly(5.0)),
        settings=capped(batch_usd=5.0),
        options=RunOptions(skip_backoff=True, seed_batch="b1"),
    )
    assert summary.budget_exhausted and summary.stopped_by == "batch budget"
    states = [t[1] for t in tasks(engine_batch) if t[0] == "explorer"]
    assert states.count("succeeded") == 1  # the first hotel's explorer ran, then the cap
    # a rerun is stopped at once, still by the batch cap
    again = run_pipeline(
        engine_batch,
        tmp_path,
        fakes(explorer=costly(5.0)),
        settings=capped(batch_usd=5.0),
        options=RunOptions(skip_backoff=True, seed_batch="b1"),
    )
    assert again.stopped_by == "batch budget"


def test_total_cap_sums_b1_to_b4_and_names_itself(engine_batch: Engine, tmp_path: Path) -> None:
    add_batch_hotel(engine_batch, "Alpha Hall", "b1")
    add_batch_hotel(engine_batch, "Beta House", "b2")
    run_pipeline(
        engine_batch,
        tmp_path,
        fakes(explorer=costly(3.0)),
        options=RunOptions(skip_backoff=True, seed_batch="b2"),
    )
    summary = run_pipeline(
        engine_batch,
        tmp_path,
        fakes(),
        settings=capped(batch_usd=60.0, total_usd=3.0),
        options=RunOptions(skip_backoff=True, seed_batch="b1"),
    )
    assert summary.stopped_by == "total budget"
