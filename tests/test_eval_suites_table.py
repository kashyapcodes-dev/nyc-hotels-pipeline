"""Spec 3 AC-23: the eval suites table on /dashboard/batches."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import Engine
from test_scale_dashboard import client, engine  # noqa: F401  (fixtures)

from nychotels.pipeline.review import ReviewDeps
from nychotels.review_ui.app import create_app
from nychotels.review_ui.dashboard import EvalRow, _evals
from nychotels.settings import load_neighborhoods, load_settings, load_sources

DASH = "\u2013"


def write(path: Path, doc: dict) -> Path:
    path.write_text(json.dumps(doc))
    return path


def test_ac23_rows_count_passed_cases_with_threshold_and_mode(tmp_path: Path) -> None:
    doc = {
        "mode": "replay",
        "suites": [
            {
                "suite": "b_suite",
                "threshold": 0.9,
                "cases": [{"passed": True}, {"passed": False}, {"passed": True}],
            },
            {"suite": "a_suite", "threshold": 1.0, "cases": [{"passed": True}]},
        ],
    }
    assert _evals(write(tmp_path / "l.json", doc)) == [
        EvalRow("a_suite", 1, 1, "1", "replay"),
        EvalRow("b_suite", 2, 3, "0.9", "replay"),
    ]


def test_ac23_missing_keys_show_a_dash(tmp_path: Path) -> None:
    rows = _evals(write(tmp_path / "l.json", {"suites": [{"suite": "s"}]}))
    assert rows == [EvalRow("s", 0, 0, DASH, DASH)]


def test_ac23_page_has_table_not_old_heading(client: TestClient) -> None:  # noqa: F811
    html = client.get("/dashboard/batches").text
    assert "Current eval pass rates" not in html
    sec = html.split("<h2>Eval suites</h2>")[1].split("</section>")[0]
    assert "<th>threshold</th>" in sec and "<th>run mode</th>" in sec
    assert "verifier_planted_false" in sec and "no eval results recorded" not in sec
    assert "<svg" not in sec


def test_ac23_no_results_file_says_so(engine: Engine, tmp_path: Path) -> None:  # noqa: F811
    assert _evals(tmp_path / "absent.json") == []
    deps = ReviewDeps(
        engine=engine,
        settings=load_settings(),
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
        reviewer_id="kp",
        snapshot_dir=tmp_path,
    )
    c = TestClient(
        create_app(deps, eval_results=tmp_path / "absent.json"),
        base_url="http://127.0.0.1:8001",
        client=("127.0.0.1", 50000),
    )
    assert "no eval results recorded" in c.get("/dashboard/batches").text
