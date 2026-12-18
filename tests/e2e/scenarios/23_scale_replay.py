"""Spec 23, replay (offline, $0): the batch protocol's code paths on a fictional 3-hotel batch `fx1`.

`seed load --batch fx1` (the repo call the CLI makes) -> `run --batch fx1` through the orchestrator
with scripted role runners (no model: departure from the spec's cassettes, see the spec notes)
-> `GET /dashboard` shows the fx1 funnel row, trend point and cost and none of the fixture hotel
names -> a tiny `batch_usd` stops a rerun and names the batch cap. Backup/restore (spec 12),
audit report (12) and retro (22) have their own scenarios.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import db_url_for_tests, recreate_database
from e2e.scenario_registry import E2ERun, scenario
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from test_orchestrator import add_batch_hotel, fakes, run_pipeline
from test_scale_run import capped, costly

from nychotels.pipeline.orchestrator import RunOptions
from nychotels.pipeline.review import ReviewDeps
from nychotels.review_ui.app import create_app
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.store.db import init_db

NAMES = ("Fixture Grand Hotel", "Fixture Lodge Two", "Fixture Suites Three")


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_scale_e2e"))
    init_db(eng)
    yield eng
    eng.dispose()


@scenario("scale_replay", mode="replay")
def test_scale_replay(engine: Engine, tmp_path: Path, e2e: E2ERun) -> None:
    for name in NAMES:
        add_batch_hotel(engine, name, "fx1")
    options = RunOptions(skip_backoff=True, seed_batch="fx1")
    summary = run_pipeline(engine, tmp_path, fakes(explorer=costly(1.0)), options=options)
    assert not summary.budget_exhausted and summary.gathered == 3

    deps = ReviewDeps(
        engine=engine,
        settings=load_settings(),
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
        reviewer_id="kp",
        snapshot_dir=tmp_path,
    )
    client = TestClient(
        create_app(deps), base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000)
    )
    page = client.get("/dashboard/batches")
    assert page.status_code == 200
    html = page.text
    assert "<td>fx1</td><td>3</td>" in html  # funnel row: 3 loaded
    assert "3.00" in html  # cost: three $1 explorer runs
    assert (
        "fx1"
        in html.split("Published hotels: first-pass or human claim</h2>")[1].split("</section>")[0]
    )
    for name in NAMES:
        assert name not in html and name.lower().replace(" ", "-") not in html

    add_batch_hotel(engine, "Fixture Annex Four", "fx1")  # new work, but the ledger is $3
    capped_run = run_pipeline(
        engine, tmp_path, fakes(), settings=capped(batch_usd=0.5), options=options
    )
    assert capped_run.budget_exhausted and capped_run.stopped_by == "batch budget"
    e2e.counts["hotels"] = 4
