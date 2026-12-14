"""Spec 12, live (replays its recording, $0; `make e2e-record SCENARIO=12` re-records, ~$2):
`hotels run --hotel hotel-edison` on one seed hotel in a throwaway database seeded with the 20
seed hotels (frozen as the scenario's base, `tests/e2e/recording.py`; the room, aspects,
summary and places passes are off), one review action through the UI's TestClient, then
`hotels audit report --batch seed20`. Asserts the gate's and the reviewer's events appear.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from e2e.recording import Recorded, scenario_db
from e2e.scenario_registry import E2ERun, scenario
from pass_skips import skip_passes
from pydantic import TypeAdapter
from sqlalchemy import Engine, text
from test_review import REVIEWER, local_client, token
from typer.testing import CliRunner

from nychotels.cli import app
from nychotels.domain.models import SeedHotel
from nychotels.pipeline.orchestrator import RunOptions
from nychotels.pipeline.review import ReviewDeps
from nychotels.review_ui.app import create_app
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.sources.neighborhoods import seed_neighborhoods
from nychotels.store.db import make_engine
from nychotels.store.hotel_repo import HotelRepo

REPO = Path(__file__).resolve().parents[3]
SLUG = "hotel-edison"


@scenario("audit_live", mode="live", est_cost_usd=2.0)
def test_audit_live(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, e2e: E2ERun) -> None:
    monkeypatch.setenv("REVIEWER_ID", REVIEWER)
    skip_passes(monkeypatch, "room", "aspects", "summary", "places")
    with scenario_db("12_audit", monkeypatch, seed=_seed) as rec:
        _body(rec, tmp_path, e2e)


def _seed(engine: Engine) -> None:
    with engine.begin() as conn:
        seed_neighborhoods(conn)
        hand = TypeAdapter(list[SeedHotel]).validate_python(
            yaml.safe_load((REPO / "data" / "seed" / "hotels_20.yaml").read_text())
        )
        repo = HotelRepo(conn)
        for s in hand:
            repo.add_seeded(s, "seed20")


def _body(rec: Recorded, tmp_path: Path, e2e: E2ERun) -> None:
    engine, url = rec.engine, rec.url
    summary = rec.run("run", RunOptions(hotel=SLUG))
    assert not summary.failed, summary.failed
    runner = CliRunner()
    with engine.connect() as conn:
        e2e.charge_runs(
            conn, list(conn.execute(text("SELECT id FROM pipeline.agent_runs")).scalars())
        )
        gate_events = conn.execute(
            text("SELECT count(*) FROM audit.claim_events WHERE actor = 'gate'")
        ).scalar_one()
        item = conn.execute(
            text(
                "SELECT q.id, c.id FROM pipeline.review_queue q"
                " JOIN evidence.claims c ON c.hotel_id = q.hotel_id"
                " AND c.attribute = q.detail->>'attribute' AND c.asserted_by IS NULL"
                " WHERE q.status = 'open' ORDER BY q.created_at LIMIT 1"
            )
        ).first()
    assert gate_events > 0

    reviewed = 0
    if item is not None:  # the hotel needed a person: approve the first agent claim
        deps = ReviewDeps(
            engine=engine,
            settings=load_settings(),
            sources=load_sources(),
            neighborhoods=load_neighborhoods(),
            reviewer_id=REVIEWER,
            snapshot_dir=tmp_path,
        )
        client = local_client(create_app(deps))
        csrf = token(client, f"/items/{item[0]}")
        res = client.post(
            f"/items/{item[0]}/approve",
            data={"csrf_token": csrf, "claim_id": str(item[1]), "reason": "other"},
        )
        assert res.status_code == 200, res.text
        reviewed = 1

    out = runner.invoke(app, ["audit", "report", "--batch", "seed20", "--json"])
    assert out.exit_code == 0, out.output
    report = json.loads(out.output)
    (row,) = report["batch_kpis"]
    assert row["seed_batch"] == "seed20" and row["hotels"] == 20
    with make_engine(url).connect() as conn:
        events = conn.execute(text("SELECT count(*) FROM audit.review_events")).scalar_one()
    assert events == reviewed
    e2e.counts = {"gate_claim_events": gate_events, "review_events": events}
