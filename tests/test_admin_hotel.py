"""Spec 3: the hotel evidence page (`GET /hotels/{id}`)."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import db_url_for_tests, recreate_database
from fastapi.testclient import TestClient
from helpers import make_claim, make_hotel, make_run, make_snapshot, q
from sqlalchemy import Connection, Engine
from test_admin_list import _database

from nychotels.pipeline.review import ReviewDeps
from nychotels.review_ui.app import create_app
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.store.db import init_db

XSS = "<script>alert(1)</script>"


def seed(c: Connection) -> dict[str, uuid.UUID]:
    """A hotel with something in every section, and one with nothing."""
    full = make_hotel(c, "full", "published")
    empty = make_hotel(c, "empty", "discovered")
    run = make_run(c, "explorer", full)
    q(c, "UPDATE pipeline.agent_runs SET cost_usd = 2.5 WHERE id = :i", i=run)
    page = make_snapshot(c, "https://hotel.example/about", "hotel.example")
    bad = make_snapshot(c, "javascript:alert(2)", "bad.example")

    def claim(attribute: str, value: str, status: str, snap: int = page, **kw: object) -> uuid.UUID:
        return make_claim(c, full, run, snap, attribute, value, status=status, **kw)  # type: ignore[arg-type]

    accepted = claim("name", "Accepted Name", "accepted")
    claim("name", "Old Name", "superseded")
    claim("name", "Wrong Name", "rejected", bad)
    other = make_snapshot(c, "https://check.example/1", "check.example")
    hostile = claim("address_line1", XSS, "pending")
    q(c, "UPDATE evidence.claims SET evidence_excerpt = :x WHERE id = :i", x=XSS, i=hostile)
    q(
        c,
        "INSERT INTO evidence.verifications (claim_id, agent_run_id, evidence_snapshot_id,"
        " verdict, evidence_excerpt, confidence, rationale)"
        " VALUES (:c, :r, :s, 'contradicts', 'check quote', 0.8, 'the page says otherwise')",
        c=accepted,
        r=make_run(c, "verifier", full),
        s=other,
    )
    room = q(
        c,
        "INSERT INTO core.room_types (hotel_id, name, status)"
        " VALUES (:h, 'Ghost Suite', 'rejected') RETURNING id",
        h=full,
    ).scalar_one()
    claim("bed_config", "king", "rejected", entity_type="room_type", entity_id=room)
    cafe = q(
        c,
        "INSERT INTO core.nearby_places (hotel_id, kind, name)"
        " VALUES (:h, 'cafe', 'Corner Cafe') RETURNING id",
        h=full,
    ).scalar_one()
    place_field = q(
        c,
        "SELECT attribute FROM evidence.field_policies WHERE entity_type = 'nearby_place' LIMIT 1",
    ).scalar_one()
    claim(place_field, "near", "pending", entity_type="nearby_place", entity_id=cafe)
    q(
        c,
        "INSERT INTO pipeline.onboarding_decisions"
        " (hotel_id, decision, hotel_confidence, policy_version, decided_by)"
        " VALUES (:h, 'queued_for_review', 0.5, 'policy-7', 'gate')",
        h=full,
    )
    summary = q(
        c,
        "INSERT INTO content.hotel_summaries"
        " (hotel_id, version, status, template_version, body_md, agent_run_id)"
        " VALUES (:h, 1, 'published', 't', 'b', :r) RETURNING id",
        h=full,
        r=run,
    ).scalar_one()
    q(
        c,
        "INSERT INTO content.summary_statements (summary_id, position, section, text)"
        " VALUES (:s, 1, 'overview', :t)",
        s=summary,
        t=f"Quiet rooms {XSS}",
    )
    q(
        c,
        "INSERT INTO content.review_aspects"
        " (hotel_id, theme, positive, negative, neutral, sources, contested)"
        " SELECT :h, enum_first(NULL::content.review_theme), 3, 1, 0, 3, true",
        h=full,
    )
    item = q(
        c,
        "INSERT INTO pipeline.review_queue (hotel_id, claim_id, reason)"
        " VALUES (:h, :c, 'conflict') RETURNING id",
        h=full,
        c=accepted,
    ).scalar_one()
    return {"full": full, "empty": empty, "item": item}


@pytest.fixture(scope="module")
def seeded() -> Iterator[tuple[Engine, dict[str, uuid.UUID]]]:
    eng = recreate_database(db_url_for_tests("_hotel"))
    init_db(eng)
    with eng.begin() as c:
        ids = seed(c)
    yield eng, ids
    eng.dispose()


@pytest.fixture
def engine(seeded: tuple[Engine, dict[str, uuid.UUID]]) -> Engine:
    return seeded[0]


@pytest.fixture
def ids(seeded: tuple[Engine, dict[str, uuid.UUID]]) -> dict[str, uuid.UUID]:
    return seeded[1]


@pytest.fixture
def client(engine: Engine, tmp_path: Path) -> TestClient:
    deps = ReviewDeps(
        engine=engine,
        settings=load_settings(),
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
        reviewer_id="kp",
        snapshot_dir=tmp_path,
    )
    return TestClient(
        create_app(deps), base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000)
    )


def shown(client: TestClient, hotel_id: uuid.UUID) -> str:
    response = client.get(f"/hotels/{hotel_id}")
    assert response.status_code == 200
    return response.text


def test_ac13_list_links_to_page_with_states_and_accepted_values(
    client: TestClient, ids: dict[str, uuid.UUID]
) -> None:
    assert f'href="/hotels/{ids["full"]}"' in client.get("/hotels").text
    html = re.sub(r' title="[^"]*"', "", " ".join(shown(client, ids["full"]).split()))
    assert "<td>name</td><td>accepted</td><td><code>&#34;Accepted Name&#34;</code></td>" in html
    assert "<td>address_line1</td><td>pending</td><td>\N{EN DASH}</td>" in html
    assert "<td>geo</td><td>none</td><td>\N{EN DASH}</td>" in html


def test_ac14_every_claim_with_evidence_and_checks(
    client: TestClient, ids: dict[str, uuid.UUID]
) -> None:
    html = shown(client, ids["full"])
    for text in ("Accepted Name", "Old Name", "Wrong Name", "superseded", "rejected", "quote"):
        assert text in html
    for text in ("contradicts", "the page says otherwise", "check quote"):
        assert text in html
    assert "Room Ghost Suite (rejected)" in html and "bed_config" in html
    assert "cafe Corner Cafe" in html


def test_ac14_text_is_escaped_and_only_web_urls_linked(
    client: TestClient, ids: dict[str, uuid.UUID]
) -> None:
    html = shown(client, ids["full"])
    assert XSS not in html
    assert html.count("&lt;script&gt;alert(1)&lt;/script&gt;") >= 3  # value, excerpt, summary
    assert '<a href="https://hotel.example/about" rel="noopener noreferrer">' in html
    assert "javascript:alert(2)" in html and 'href="javascript:' not in html


def test_ac15_other_sections(client: TestClient, ids: dict[str, uuid.UUID]) -> None:
    html = shown(client, ids["full"])
    for text in ("queued_for_review", "policy-7", "Ghost Suite", "Corner Cafe", "Quiet rooms"):
        assert text in html
    assert "contested" in html and "$2.50" in html
    assert f'href="/items/{ids["item"]}"' in html


def test_ac15_empty_sections_say_so(client: TestClient, ids: dict[str, uuid.UUID]) -> None:
    html = shown(client, ids["empty"])
    for what in ("claims", "gate decisions", "rooms", "places", "summary", "review aspects"):
        assert f"No {what}." in html
    assert "No open review items." in html and "$0.00" in html


@pytest.mark.parametrize("hotel_id", ["nope", "00000000-0000-0000-0000-000000000000"])
def test_ac16_unknown_hotel_is_404(client: TestClient, hotel_id: str) -> None:
    assert client.get(f"/hotels/{hotel_id}").status_code == 404


def test_database_unchanged(engine: Engine, client: TestClient, ids: dict[str, uuid.UUID]) -> None:
    with engine.connect() as c:
        before = _database(c)
    shown(client, ids["full"])
    shown(client, ids["empty"])
    with engine.connect() as c:
        assert _database(c) == before
