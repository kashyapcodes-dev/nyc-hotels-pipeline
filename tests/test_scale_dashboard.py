"""Spec 23: ops views, `/dashboard`, spend caps and `--batch` scoping, on a real database."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import db_url_for_tests, recreate_database
from fastapi.testclient import TestClient
from helpers import make_claim, make_hotel, make_run, make_snapshot, q, verify
from sqlalchemy import Connection, Engine

from nychotels.domain.scope import Scope
from nychotels.pipeline.review import ReviewDeps
from nychotels.pipeline.scheduler import BatchCaps, BudgetGuard, StopReason
from nychotels.review_ui.app import create_app
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.store.db import init_db
from nychotels.store.hotel_repo import HotelRepo

NAMES = ("Secret Plaza", "Hidden Arms", "Quiet Inn", "Lone Lodge")


@pytest.fixture(scope="module")
def engine() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_scale"))
    init_db(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def conn(engine: Engine) -> Iterator[Connection]:
    with engine.connect() as c:
        tx = c.begin()
        yield c
        tx.rollback()


def hotel(conn: Connection, slug: str, batch: str | None, status: str) -> uuid.UUID:
    hid = make_hotel(conn, slug, status)
    q(
        conn,
        "UPDATE core.hotels SET seed_batch = :b, name = :n WHERE id = :i",
        b=batch,
        n=slug,
        i=hid,
    )
    return hid


def spend(conn: Connection, hid: uuid.UUID, usd: float, role: str = "explorer") -> None:
    rid = make_run(conn, role, hid)
    q(conn, "UPDATE pipeline.agent_runs SET cost_usd = :c WHERE id = :i", c=usd, i=rid)


def human_claim(conn: Connection, hid: uuid.UUID) -> None:
    claim = make_claim(
        conn,
        hid,
        make_run(conn, "explorer", hid),
        make_snapshot(conn, "https://h.example/1", "h.example"),
    )
    q(
        conn,
        "UPDATE evidence.claims SET agent_run_id = NULL, asserted_by = 'kp' WHERE id = :c",
        c=claim,
    )


def view(conn: Connection, name: str, where: str = "true") -> list[dict[str, Any]]:
    return [dict(r) for r in q(conn, f"SELECT * FROM ops.{name} WHERE {where}").mappings()]


def seed_two_batches(conn: Connection) -> None:
    q(conn, "DELETE FROM core.hotels")  # rolled back with the test
    for i, status in enumerate(("published", "published", "needs_review", "enriching")):
        hid = hotel(conn, f"b1-{i}", "b1", status)
        spend(conn, hid, 2.0)
        if i == 0:
            human_claim(conn, hid)
    hotel(conn, "b2-0", "b2", "rejected")
    hotel(conn, "none-0", None, "published")  # never appears: no batch


def test_view_math(conn: Connection) -> None:
    seed_two_batches(conn)
    assert view(conn, "v_dash_funnel", "seed_batch = 'b1'") == [
        {
            "seed_batch": "b1",
            "loaded": 4,
            "published": 2,
            "needs_review": 1,
            "rejected": 0,
            "other": 1,
        }
    ]
    kpi = view(conn, "v_dash_batch_kpis", "seed_batch = 'b1'")[0]
    assert kpi["published"] == 2 and kpi["human_claims"] == 1
    assert (
        float(kpi["human_claims_per_published"]) == 0.5
        and float(kpi["first_pass_publish_rate"]) == 0.5
    )
    cost = view(conn, "v_dash_cost", "seed_batch = 'b1'")[0]
    assert (
        float(cost["cost_usd"]) == 8.0 and float(cost["cost_per_published_usd"]) == 4.0
    )  # 4 + human run
    assert {r["seed_batch"] for r in view(conn, "v_dash_funnel")} == {"b1", "b2"}


def test_zero_published_is_null_and_no_hotels_is_absent(conn: Connection) -> None:
    seed_two_batches(conn)
    kpi = view(conn, "v_dash_batch_kpis", "seed_batch = 'b2'")[0]
    assert kpi["human_claims_per_published"] is None and kpi["first_pass_publish_rate"] is None
    assert view(conn, "v_dash_cost", "seed_batch = 'b2'")[0]["cost_per_published_usd"] is None
    assert view(conn, "v_dash_funnel", "seed_batch = 'b3'") == []
    assert view(conn, "v_batch_spend", "seed_batch = 'b3'") == []


def test_verification_rates_and_latency(conn: Connection) -> None:
    q(conn, "DELETE FROM core.hotels")
    hid = hotel(conn, "v-0", "b1", "published")
    run = make_run(conn, "explorer", hid)
    vrun = make_run(conn, "verifier", hid)
    for i, verdict in enumerate(("supports", "supports", "contradicts", "insufficient")):
        snap = make_snapshot(conn, f"https://e{i}.example/x", f"e{i}.example")
        own = make_snapshot(conn, f"https://c{i}.example/x", f"c{i}.example")
        claim = make_claim(conn, hid, run, own, "name" if i < 3 else "official_url")
        verify(conn, claim, vrun, None if verdict == "insufficient" else snap, verdict)
    rates = {r["attribute"]: r for r in view(conn, "v_dash_verification_rates")}
    assert (rates["name"]["supports"], rates["name"]["contradicts"], rates["name"]["total"]) == (
        2,
        1,
        3,
    )
    assert rates["official_url"]["inconclusive"] == 1
    q(
        conn,
        "UPDATE pipeline.agent_runs SET started_at = now() - interval '10 seconds', ended_at = now()",
    )
    lat = {r["role"]: r for r in view(conn, "v_dash_latency")}
    assert (
        9000 <= float(lat["verifier"]["p95_latency_ms"]) <= 11000 and lat["verifier"]["runs"] == 1
    )


def test_views_hold_no_identifying_columns(conn: Connection) -> None:
    cols = (
        q(
            conn,
            """SELECT column_name FROM information_schema.columns WHERE table_schema = 'ops'
           AND (table_name LIKE 'v\\_dash\\_%' OR table_name = 'v_batch_spend')""",
        )
        .scalars()
        .all()
    )
    assert not {"hotel_id", "slug", "name", "value", "text", "excerpt"} & set(cols)


def test_app_web_has_no_ops_access(engine: Engine) -> None:
    with engine.connect() as c:
        assert not q(
            c, "SELECT has_table_privilege('app_web', 'ops.v_dash_funnel', 'SELECT')"
        ).scalar_one()
        assert q(
            c, "SELECT has_table_privilege('app_pipeline', 'ops.v_dash_funnel', 'SELECT')"
        ).scalar_one()


# ----------------------------------------------------------------------------- spend caps
def guard(engine: Engine, caps: BatchCaps | None, run_usd: float = 10.0) -> BudgetGuard:
    return BudgetGuard(engine, run_usd, caps)


@pytest.fixture
def committed(engine: Engine) -> Iterator[Engine]:
    """The guard opens its own connection, so the ledger rows must be committed."""
    with engine.begin() as c:
        q(c, "DELETE FROM core.hotels")
    yield engine
    with engine.begin() as c:
        q(c, "DELETE FROM pipeline.agent_runs")
        q(c, "DELETE FROM core.hotels")


def test_caps_stop_with_the_right_reason(committed: Engine) -> None:
    with committed.begin() as c:
        spend(c, hotel(c, "x-1", "b1", "enriching"), 50.0)
        spend(c, hotel(c, "x-2", "b2", "enriching"), 30.0)
        spend(c, hotel(c, "x-9", "fx1", "enriching"), 99.0)  # outside b1..b4: not in the total
        run = q(
            c, "INSERT INTO pipeline.pipeline_runs (trigger) VALUES ('manual') RETURNING id"
        ).scalar_one()
    caps = BatchCaps("b1", 60.0, 220.0)
    assert guard(committed, caps).exhausted(run) is None
    g = guard(committed, BatchCaps("b1", 50.0, 220.0))
    assert g.exhausted(run) is StopReason.BATCH_BUDGET and g.stopped is StopReason.BATCH_BUDGET
    assert guard(committed, BatchCaps("b1", 60.0, 80.0)).exhausted(run) is StopReason.TOTAL_BUDGET
    assert (
        guard(committed, BatchCaps("b1", 60.0, 81.0)).exhausted(run) is None
    )  # fx1's 99 not counted
    assert guard(committed, None).exhausted(run) is None  # no --batch: only the run cap


def test_run_cap_wins_and_is_reported_first(committed: Engine) -> None:
    with committed.begin() as c:
        hid = hotel(c, "x-1", "b1", "enriching")
        run = q(
            c, "INSERT INTO pipeline.pipeline_runs (trigger) VALUES ('manual') RETURNING id"
        ).scalar_one()
        rid = make_run(c, "explorer", hid)
        q(
            c,
            "UPDATE pipeline.agent_runs SET cost_usd = 5, pipeline_run_id = :r WHERE id = :i",
            r=run,
            i=rid,
        )
    g = guard(committed, BatchCaps("b1", 1.0, 1.0), run_usd=5.0)
    assert g.exhausted(run) is StopReason.BUDGET


def test_scope_selects_only_the_batch(conn: Connection) -> None:
    q(conn, "DELETE FROM core.hotels")
    hotel(conn, "s-1", "b1", "enriching")
    hotel(conn, "s-2", "b2", "enriching")
    repo = HotelRepo(conn)
    assert [h.slug for h in repo.scoped(Scope(seed_batch="b1"))] == ["s-1"]
    assert len(repo.scoped(Scope())) == 2
    assert len(repo.in_batch("b2")) == 1


# ----------------------------------------------------------------------------- the page
@pytest.fixture
def client(engine: Engine, tmp_path: Path) -> TestClient:
    latest = tmp_path / "latest.json"
    latest.write_text(
        json.dumps(
            {
                "mode": "replay",
                "suites": [
                    {
                        "suite": "verifier_planted_false",
                        "threshold": 1.0,
                        "cases": [{"passed": True}],
                    }
                ],
            }
        )
    )
    deps = ReviewDeps(
        engine=engine,
        settings=load_settings(),
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
        reviewer_id="kp",
        snapshot_dir=tmp_path,
    )
    return TestClient(
        create_app(deps, eval_results=latest),
        base_url="http://127.0.0.1:8001",
        client=("127.0.0.1", 50000),
    )


def test_dashboard_renders_deterministically_without_hotel_detail(
    engine: Engine, client: TestClient
) -> None:
    with engine.begin() as c:
        q(c, "DELETE FROM core.hotels")
        for i, name in enumerate(NAMES):
            h = hotel(c, f"{name.lower().replace(' ', '-')}", "b1" if i < 3 else None, "published")
            spend(c, h, 1.0)
    try:
        a, b = client.get("/dashboard/batches"), client.get("/dashboard/batches")
        assert a.status_code == 200 and a.content == b.content
        html = a.text
        for name in NAMES:
            assert name.lower().replace(" ", "-") not in html and name not in html
        assert (
            "<td>b1</td>" in html
            and "<td>b3</td>" not in html
            and "<script" not in html.split("</head>")[1].split("<script>")[0]
        )
        assert "verifier_planted_false" in html and "1 of 1" in html
    finally:
        with engine.begin() as c:
            q(c, "DELETE FROM pipeline.agent_runs")
            q(c, "DELETE FROM core.hotels")


def test_dashboard_with_no_batches_says_no_data(engine: Engine, client: TestClient) -> None:
    with engine.begin() as c:
        q(c, "DELETE FROM core.hotels")
    r = client.get("/dashboard/batches")
    assert r.status_code == 200 and "no data yet" in r.text


def test_site_has_no_dashboard_page() -> None:
    from nychotels.paths import REPO_ROOT

    site = REPO_ROOT / "src" / "nychotels" / "site"
    assert not [
        p
        for p in site.rglob("*")
        if p.is_file() and "dashboard" in p.read_text(errors="ignore").lower()
    ]
