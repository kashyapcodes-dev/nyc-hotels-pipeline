"""Spec 23, live (owner-driven, est. $220 across b1..b4): spends nothing itself.

Run after all four batches exist (`docs/runbook-batches.md`): the views return a row per batch,
`ops.v_batch_spend` totals stay within `[batches] total_usd`, and `/dashboard` renders.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from e2e.scenario_registry import E2ERun, scenario
from fastapi.testclient import TestClient
from sqlalchemy import text

from nychotels.domain.roles import DbRole
from nychotels.pipeline.review import ReviewDeps
from nychotels.review_ui.app import create_app
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.store.db import make_engine

BATCHES = ("b1", "b2", "b3", "b4")


@scenario("scale_live", mode="live", est_cost_usd=0)
def test_scale_live(tmp_path: Path, e2e: E2ERun) -> None:
    settings = load_settings()
    engine = make_engine(settings.runtime.db_url(DbRole.OWNER))
    with engine.connect() as c:
        have = set(c.execute(text("SELECT seed_batch FROM ops.v_dash_funnel")).scalars())
        spent = float(
            c.execute(
                text(
                    "SELECT coalesce(sum(cost_usd), 0) FROM ops.v_batch_spend WHERE seed_batch = ANY(:b)"
                ),
                {"b": list(BATCHES)},
            ).scalar_one()
        )
    if not set(BATCHES) <= have:
        pytest.skip(f"UNMET-PENDING: batches {sorted(set(BATCHES) - have)} not loaded yet")
    assert spent <= settings.batches.total_usd
    deps = ReviewDeps(
        engine=engine,
        settings=settings,
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
        reviewer_id="kp",
        snapshot_dir=tmp_path,
    )
    client = TestClient(
        create_app(deps), base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000)
    )
    assert client.get("/dashboard").status_code == 200
    e2e.sections.append(f"b1..b4 notional spend ${spent:.2f} (counts only)")
