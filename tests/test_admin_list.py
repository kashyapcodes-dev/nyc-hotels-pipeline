"""Spec 3: the hotel list page (`GET /hotels`) and its filters."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import pytest
from conftest import db_url_for_tests, recreate_database
from fastapi.testclient import TestClient
from helpers import q
from sqlalchemy import Connection, Engine
from test_inventory import seed_mixed

from nychotels.pipeline.review import ReviewDeps
from nychotels.review_ui import app as app_module
from nychotels.review_ui.app import create_app
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.store.db import init_db
from nychotels.store.inventory_repo import HotelFacts, read_hotels

ALL = {"loaded", "claims", "verified", "decided", "full", "bare"}


@pytest.fixture(scope="module")
def engine() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_list"))
    init_db(eng)
    with eng.begin() as c:
        seed_mixed(c)
    yield eng
    eng.dispose()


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


class Table(HTMLParser):
    """Cell texts of every table row."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._in_cell = False
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.rows.append([])
        elif tag in ("td", "th"):
            self.rows[-1].append("")
            self._in_cell = True

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th"):
            self._in_cell = False
            self.rows[-1][-1] = " ".join(self.rows[-1][-1].split())

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self.rows[-1][-1] += data


def listed(client: TestClient, **params: str) -> list[list[str]]:
    response = client.get("/hotels", params=params)
    assert response.status_code == 200
    return Table(response.text).rows[1:]  # without the header


def names(client: TestClient, **params: str) -> set[str]:
    return {row[0] for row in listed(client, **params)}


def test_ac10_columns(engine: Engine, client: TestClient) -> None:
    html = client.get("/hotels").text
    header, *rows = Table(html).rows
    assert header == [
        "name",
        "batch",
        "status",
        "accepted attributes",
        "open review items",
        "last updated (UTC)",
    ]
    with engine.connect() as c:
        total = q(
            c, "SELECT count(*) FROM evidence.field_policies WHERE entity_type = 'hotel'"
        ).scalar_one()
        updated = {h.name: h.updated_at for h in read_hotels(c)}
    by_name = {r[0]: r for r in rows}
    assert set(by_name) == ALL and [r[0] for r in rows] == sorted(ALL)
    stamp = f"{updated['full'].astimezone(UTC):%Y-%m-%d %H:%M}"
    assert by_name["full"][1:] == ["b1", "published", f"2 of {total}", "0", stamp]
    assert by_name["decided"][1:5] == ["b2", "needs_review", f"0 of {total}", "2"]
    assert by_name["bare"][1] == "\N{EN DASH}"
    assert "6 hotels" in html


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"batch": "b1"}, {"loaded", "claims", "full"}),
        ({"batch": "_none"}, {"bare"}),
        ({"status": "published"}, {"full", "bare"}),
        ({"attr": "name", "state": "accepted"}, {"full"}),
        ({"attr": "name", "state": "verified"}, {"verified"}),
        ({"q": "ULL"}, {"full"}),
        ({"cohort": "no_rooms"}, {"bare"}),
        ({"batch": "b1", "status": "published"}, {"full"}),
        ({"batch": "b2", "cohort": "decided", "q": "ci"}, {"decided"}),
        ({"batch": "b1", "attr": "name", "state": "none", "status": "discovered"}, {"loaded"}),
        ({"batch": "", "status": "", "attr": "", "state": "", "q": "", "cohort": ""}, ALL),
    ],
)
def test_ac11_filters_combine(
    client: TestClient, params: dict[str, str], expected: set[str]
) -> None:
    assert names(client, **params) == expected


@pytest.mark.parametrize(
    "params",
    [
        {"batch": "zz"},
        {"status": "zz"},
        {"cohort": "zz"},
        {"attr": "zz", "state": "none"},
        {"attr": "name", "state": "zz"},
        {"q": "nothing like this"},
    ],
)
def test_ac11_unknown_value_lists_nothing(client: TestClient, params: dict[str, str]) -> None:
    assert listed(client, **params) == []
    assert "0 hotels" in client.get("/hotels", params=params).text


def test_form_is_get_and_keeps_the_filter(client: TestClient) -> None:
    html = client.get(
        "/hotels",
        params={
            "batch": "b1",
            "status": "published",
            "attr": "name",
            "state": "accepted",
            "q": '"u',
            "cohort": "no_places",
        },
    ).text
    assert 'method="get"' in html and 'method="post"' not in html
    assert '<input type="hidden" name="cohort" value="no_places">' in html
    for value in ("b1", "published", "name", "accepted"):
        assert f'<option value="{value}" selected>' in html
    assert 'value="&#34;u"' in html
    assert '<a href="/hotels">Hotels</a>' in html


def _database(conn: Connection) -> dict[str, Any]:
    tables = q(
        conn,
        "SELECT format('%I.%I', schemaname, tablename) FROM pg_tables"
        " WHERE schemaname NOT IN ('pg_catalog', 'information_schema')",
    ).scalars()
    return {
        t: q(
            conn, f"SELECT md5(coalesce(string_agg(r::text, ',' ORDER BY r::text), '')) FROM {t} r"
        ).scalar_one()
        for t in tables.all()
    }


def test_database_unchanged(engine: Engine, client: TestClient) -> None:
    with engine.connect() as c:
        before = _database(c)
    client.get("/hotels")
    client.get("/hotels", params={"attr": "name", "state": "accepted", "cohort": "decided"})
    with engine.connect() as c:
        assert _database(c) == before


def test_reads_in_one_read_only_snapshot(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, str]] = []

    def spy(conn: Connection) -> list[HotelFacts]:
        seen.append(
            (
                q(conn, "SHOW transaction_isolation").scalar_one(),
                q(conn, "SHOW transaction_read_only").scalar_one(),
            )
        )
        return read_hotels(conn)

    monkeypatch.setattr(app_module, "read_hotels", spy)
    client.get("/hotels")
    assert seen == [("repeatable read", "on")]
