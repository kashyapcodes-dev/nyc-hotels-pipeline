"""Spec 3: the overview (`GET /dashboard`) and the batch charts moved to a sub-page."""

from __future__ import annotations

from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import db_url_for_tests, recreate_database
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from test_admin_list import Table, listed
from test_inventory import seed_mixed

from nychotels.domain.models import HotelStatus
from nychotels.pipeline.review import ReviewDeps
from nychotels.review_ui.app import create_app
from nychotels.review_ui.inventory import State
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.store.db import init_db
from nychotels.store.inventory_repo import read_policies

DASH = "\N{EN DASH}"


def make_engine_with(suffix: str, *, seeded: bool) -> Engine:
    engine = recreate_database(db_url_for_tests(suffix))
    init_db(engine)
    if seeded:
        with engine.begin() as c:
            seed_mixed(c)
    return engine


@pytest.fixture(scope="module")
def engine() -> Iterator[Engine]:
    eng = make_engine_with("_overview", seeded=True)
    yield eng
    eng.dispose()


@pytest.fixture(scope="module")
def empty_engine() -> Iterator[Engine]:
    eng = make_engine_with("_overview_empty", seeded=False)
    yield eng
    eng.dispose()


def make_client(engine: Engine, snapshot_dir: Path) -> TestClient:
    deps = ReviewDeps(
        engine=engine,
        settings=load_settings(),
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
        reviewer_id="kp",
        snapshot_dir=snapshot_dir,
    )
    return TestClient(
        create_app(deps), base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000)
    )


@pytest.fixture
def client(engine: Engine, tmp_path: Path) -> TestClient:
    return make_client(engine, tmp_path)


class Numbers(HTMLParser):
    """`(href, number)` of every link to the hotel list whose text is a number."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.found: list[tuple[str, int]] = []
        self._href: str | None = None
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        href = dict(attrs).get("href")
        if tag == "a" and href and urlsplit(href).path == "/hotels":
            self._href = href

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._href = None

    def handle_data(self, data: str) -> None:
        if self._href and data.strip().isdigit():
            self.found.append((self._href, int(data)))


def page(client: TestClient, **params: str) -> str:
    response = client.get("/dashboard", params=params)
    assert response.status_code == 200
    return response.text


def section(html: str, name: str) -> dict[str, list[str]]:
    """The table rows of one section, header excluded, keyed by their first cell."""
    body = html.split(f'<section id="{name}">')[1].split("</section>")[0]
    return {row[0]: row[1:] for row in Table(body).rows if row}


def linked_numbers(engine: Engine) -> int:
    """Headlines, funnel stages, statuses and hotel attribute cells."""
    with engine.connect() as c:
        attributes = sum(p.entity_type.value == "hotel" for p in read_policies(c))
    return 6 + 5 + len(HotelStatus) + attributes * len(State)


@pytest.mark.parametrize("batch", ["", "b1", "b2", "_none"])
def test_ac12_every_hotel_count_opens_that_many_rows(
    engine: Engine, client: TestClient, batch: str
) -> None:
    numbers = Numbers(page(client, batch=batch)).found
    assert len(numbers) == linked_numbers(engine)
    rows: dict[str, int] = {}
    for href, n in numbers:
        params = {k: v[0] for k, v in parse_qs(urlsplit(href).query).items()}
        assert params.get("batch", "") == batch, href
        if href not in rows:
            rows[href] = len(listed(client, **params))
        assert rows[href] == n, href


def test_ac1_headlines(client: TestClient) -> None:
    head = section(page(client), "headlines")
    assert {label: cells[0] for label, cells in head.items()} == {
        "hotels": "6",
        "published": "2 (33.3%)",
        "needs review": "1",
        "open review items": "2",
        "average accepted attributes per published hotel": head[
            "average accepted attributes per published hotel"
        ][0],
        "published without rooms": "1",
        "published without places": "1",
        "published without a summary": "1",
        "accepted claims past expiry": "0",
        "total agent cost (USD)": "4.00 (1.00 tied to no hotel)",
        "cost per published hotel (USD)": "2.00",
    }
    assert head["average accepted attributes per published hotel"][0].startswith("1.0 of ")


def test_ac2_ac3_funnel_and_statuses(client: TestClient) -> None:
    html = page(client)
    assert section(html, "funnel") == {
        "stage": ["hotels", "% of loaded", "drop"],
        "loaded": ["6", "100.0%", DASH],
        "has claims": ["5", "83.3%", "1"],
        "has verifications": ["4", "66.7%", "1"],
        "gate decided": ["3", "50.0%", "1"],
        "published": ["2", "33.3%", "1"],
    }
    statuses = section(html, "statuses")
    assert set(statuses) == {"status", *(s.value for s in HotelStatus)}
    assert sum(int(statuses[s.value][0]) for s in HotelStatus) == 6


def test_ac4_ac5_attribute_tables(client: TestClient) -> None:
    html = page(client)
    hotel = section(html, "hotel-attributes")
    assert hotel.pop("attribute") == [s.value for s in State]
    assert all(sum(map(int, cells)) == 6 for cells in hotel.values())
    assert hotel["name required"][0] == "1" and "postal_code" in hotel
    assert "1 rooms in 1 hotels" in html
    assert "1 places in 1 hotels" in html
    assert section(html, "rooms")["sq_ft"][-1] == "1"
    assert section(html, "places")["walk_minutes required"][-1] == "1"


def test_ac6_content_and_reviews(client: TestClient) -> None:
    html = page(client)
    assert {k: v[0] for k, v in section(html, "content").items()} == {
        "hotels with a published summary": "1",
        "hotels with review aspects": "1",
    }
    assert section(html, "reviews") == {"reason": ["open items"], "conflict": ["2"]}


def test_ac7_batch_select(client: TestClient) -> None:
    html = page(client, batch="b1")
    assert '<form method="get" action="/dashboard">' in html
    assert '<option value="b1" selected>b1</option>' in html
    for value, label in (("", "all"), ("b2", "b2"), ("_none", "no batch")):
        assert f'<option value="{value}">{label}</option>' in html
    head = section(html, "headlines")
    assert head["hotels"] == ["3"] and head["total agent cost (USD)"] == ["3.00"]


def test_no_hotel_names_no_post(client: TestClient) -> None:
    html = page(client)
    for name in ("verified</a>", ">bare<", ">full<"):
        assert name not in html
    assert 'method="post"' not in html


def test_ac8_batch_charts_on_a_sub_page(client: TestClient) -> None:
    assert '<a href="/dashboard/batches">' in page(client)
    response = client.get("/dashboard/batches")
    assert response.status_code == 200
    assert '<a href="/dashboard">' in response.text.split("<h1>Batch dashboard</h1>")[1]
    for heading in ("Funnel per batch", "Cost per published hotel", "p95 latency per role"):
        assert f"<h2>{heading}</h2>" in response.text


def test_ac9_empty_database(empty_engine: Engine, tmp_path: Path) -> None:
    client = make_client(empty_engine, tmp_path)
    html = page(client)
    head = section(html, "headlines")
    assert head["hotels"] == ["0"]
    assert head["published"] == [f"0 ({DASH})"]
    assert head["average accepted attributes per published hotel"] == [DASH]
    assert head["cost per published hotel (USD)"] == [DASH]
    assert head["total agent cost (USD)"] == ["0.00 (0.00 tied to no hotel)"]
    assert section(html, "funnel")["published"] == ["0", DASH, "0"]
    assert "0 rooms in 0 hotels" in html
    assert all(n == 0 for _, n in Numbers(html).found)
