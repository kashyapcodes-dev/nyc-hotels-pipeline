"""Spec 12, replay: a scripted review session through the UI's TestClient on a throwaway,
really-committing database, then the audit tables and `ops` views are checked.

Session: approve an agent claim, correct a field with a human value (the gate then judges
it), reject a second hotel. Offline: no network, no API.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import db_url_for_tests, recreate_database
from e2e.scenario_registry import E2ERun, scenario
from sqlalchemy import Engine, text
from test_review import REVIEWER, add_item, hotel_missing_name, local_client, open_item, token

from nychotels.pipeline.review import ReviewDeps
from nychotels.review_ui.app import create_app
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.store.db import init_db


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_audit_e2e"))
    init_db(eng)
    yield eng
    eng.dispose()


def rows(engine: Engine, sql: str, **params: Any) -> list[tuple[Any, ...]]:
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(text(sql), params)]


@scenario("audit_replay", mode="replay")
def test_audit_replay(engine: Engine, tmp_path: Path, e2e: E2ERun) -> None:
    deps = ReviewDeps(
        engine=engine,
        settings=load_settings(),
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
        reviewer_id=REVIEWER,
        snapshot_dir=tmp_path,
    )
    client = local_client(create_app(deps))
    hid, agent_claim = hotel_missing_name(engine, tmp_path)
    with engine.begin() as c:
        c.execute(text("UPDATE core.hotels SET seed_batch = 'bX' WHERE id = :h"), {"h": hid})
        doomed = c.execute(
            text(
                "INSERT INTO core.hotels (slug, dedupe_key, name, status, seed_batch)"
                " VALUES ('doomed', 'doomed', 'Doomed Inn', 'needs_review', 'bX') RETURNING id"
            )
        ).scalar_one()
    name = open_item(engine, "name")
    doomed_item = add_item(engine, doomed, "name")

    # 1. approve the explorer's name claim (viewed first, as the UI does)
    csrf = token(client, f"/items/{name}")
    res = client.post(
        f"/items/{name}/approve",
        data={
            "csrf_token": csrf,
            "claim_id": str(agent_claim),
            "reason": "agent_right_insufficient_sources",
        },
    )
    assert res.status_code == 200, res.text
    # 2. correct the postal code (an item the gate has not closed): no agent claim on it
    postal = add_item(engine, hid, "postal_code")
    csrf = token(client, f"/items/{postal}")
    res = client.post(
        f"/items/{postal}/correct",
        data={"csrf_token": csrf, "value": "10036", "reason": "not_found_online"},
    )
    assert res.status_code == 200 and "Gate: published" in res.text, res.text
    # 3. reject the second hotel
    csrf = token(client, f"/items/{doomed_item}")
    res = client.post(
        f"/items/{doomed_item}/reject", data={"csrf_token": csrf, "reason": "other", "note": "gone"}
    )
    assert res.status_code == 200, res.text

    # review events: tags, auto-class, rejected claim ids
    events = {
        r[0]: r[1:]
        for r in rows(
            engine,
            "SELECT action, reason_tag, auto_class, attribute, human_claim_id IS NOT NULL,"
            " first_viewed_at IS NOT NULL, actor, cardinality(rejected_claim_ids)"
            " FROM audit.review_events",
        )
    }
    assert events == {
        "approve": ("agent_right_insufficient_sources", None, "name", True, True, REVIEWER, 0),
        "correct": ("not_found_online", "agent_missing", "postal_code", True, True, REVIEWER, 0),
        "reject_hotel": ("other", None, "name", False, True, REVIEWER, 0),
    }
    assert rows(engine, "SELECT count(*) FROM audit.review_views")[0][0] == 3

    # claim events: the humans' claims, then the gate's decision links on the status changes
    gate_rows = rows(
        engine,
        "SELECT DISTINCT e.decision_id IS NOT NULL, d.hotel_id = :h FROM audit.claim_events e"
        " JOIN pipeline.onboarding_decisions d ON d.id = e.decision_id WHERE e.actor = 'gate'",
        h=hid,
    )
    assert gate_rows == [(True, True)]
    assert rows(
        engine,
        "SELECT count(*) FROM audit.claim_events WHERE actor = :r AND old_status IS NULL",
        r=REVIEWER,
    ) == [(2,)]
    assert rows(
        engine,
        "SELECT new_status::text FROM audit.claim_events e JOIN evidence.claims c ON c.id = e.claim_id"
        " WHERE c.attribute = 'name' AND e.actor = 'gate' ORDER BY e.id DESC LIMIT 1",
    ) == [("accepted",)]

    # KPIs: batch bX = the edited hotel (published, 7 human claims incl. 5 test setup) + the rejected one
    kpi = rows(
        engine,
        "SELECT hotels, published, human_claims, human_claims_per_published,"
        " first_pass_publish_rate, median_review_minutes IS NOT NULL"
        " FROM ops.v_batch_kpis WHERE seed_batch = 'bX'",
    )
    assert kpi == [(2, 1, 7, 7, 0, True)]
    fields = rows(
        engine,
        "SELECT attribute, human_claims, agent_missing FROM ops.v_field_interventions ORDER BY 1",
    )
    assert fields == [("name", 1, 0), ("postal_code", 1, 1)]
    assert rows(engine, "SELECT count(*) FROM ops.v_domain_corrections") == [(0,)]
    assert uuid.UUID(str(doomed))
    e2e.counts = {"review_events": 3, "review_views": 3}
