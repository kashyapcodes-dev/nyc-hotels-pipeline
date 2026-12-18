"""Spec 3: tooltips (AC-17) and best-state help text (AC-20) on the admin pages."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path

import pytest
from conftest import db_url_for_tests, recreate_database
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from test_admin_hotel import seed

from nychotels.pipeline.review import ReviewDeps
from nychotels.review_ui import help as help_text
from nychotels.review_ui.app import create_app
from nychotels.review_ui.inventory import State
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.store.db import init_db


class Tags(HTMLParser):
    """Every tag with its attributes, the text of each th/td/a, and the `<p class=muted>` texts."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.cells: list[tuple[str, dict[str, str | None], str]] = []
        self.muted: list[str] = []
        self._open: list[list[object]] = []
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        self.tags.append((tag, a))
        if tag in ("th", "td", "a") or (tag == "p" and a.get("class") == "muted"):
            self._open.append([tag, a, ""])

    def handle_data(self, data: str) -> None:
        for o in self._open:
            o[2] = str(o[2]) + data

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self._open) - 1, -1, -1):
            if self._open[i][0] == tag:
                t, a, text = self._open.pop(i)
                text = " ".join(str(text).split())
                self.cells.append((str(t), a, text))  # type: ignore[arg-type]
                if t == "p":
                    self.muted.append(text)
                break


@pytest.fixture(scope="module")
def seeded() -> Iterator[tuple[Engine, dict[str, uuid.UUID]]]:
    eng = recreate_database(db_url_for_tests("_tips"))
    init_db(eng)
    with eng.begin() as c:
        ids = seed(c)
    yield eng, ids
    eng.dispose()


@pytest.fixture
def client(seeded: tuple[Engine, dict[str, uuid.UUID]], tmp_path: Path) -> TestClient:
    deps = ReviewDeps(
        engine=seeded[0],
        settings=load_settings(),
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
        reviewer_id="kp",
        snapshot_dir=tmp_path,
    )
    app = create_app(deps, strict_tips=True)
    return TestClient(app, base_url="http://127.0.0.1:8001", client=("127.0.0.1", 50000))


@pytest.fixture
def pages(client: TestClient, seeded: tuple[Engine, dict[str, uuid.UUID]]) -> dict[str, str]:
    urls = {
        "dashboard": "/dashboard",
        "hotels": "/hotels",
        "hotel": f"/hotels/{seeded[1]['full']}",
    }
    out = {}
    for name, url in urls.items():
        response = client.get(url)
        assert response.status_code == 200, url
        out[name] = response.text
    return out


def test_ac17_every_label_has_a_title(pages: dict[str, str]) -> None:
    for name, html in pages.items():
        headers = [c for c in Tags(html).cells if c[0] == "th"]
        assert headers, name
        for _, attrs, text in headers:
            assert (attrs.get("title") or "").strip(), (name, text)


def test_ac17_row_labels_have_a_title(pages: dict[str, str]) -> None:
    """Headline labels, attribute row labels and hotel-page stats."""
    tds = {t: a for tag, a, t in Tags(pages["dashboard"]).cells if tag == "td"}
    for label in ("hotels", "published", "needs review", "open review items", "name"):
        assert (tds[label].get("title") or "").strip(), label
    rows = [
        c for c in Tags(pages["hotel"]).cells if c[0] == "td" and c[2] in ("name", "address_line1")
    ]
    assert rows
    for _, attrs, text in rows:
        assert (attrs.get("title") or "").strip(), text
    stats = [
        c
        for c in Tags(pages["hotel"]).cells
        if c[0] == "p" and c[1].get("class") == "muted" and c[2].startswith("status ")
    ]
    assert stats


def test_ac17_count_links_say_which_list(pages: dict[str, str]) -> None:
    links = [
        c
        for c in Tags(pages["dashboard"]).cells
        if c[0] == "a"
        and "/hotels?" in (c[1].get("href") or "")
        and c[2].isdigit()  # not svg segments
    ]
    assert links
    for _, attrs, _ in links:
        assert (attrs.get("title") or "").startswith("Opens the list of hotels: "), attrs
    published = [a for _, a, t in links if a.get("title") == "Opens the list of hotels: published"]
    assert published


def test_ac17_statuses_and_stages_have_text(pages: dict[str, str]) -> None:
    cells = {t: a for tag, a, t in Tags(pages["dashboard"]).cells if tag == "td"}
    for status in ("published", "needs_review", "discovered"):
        assert (cells[status].get("title") or "").strip()
    for stage in ("loaded", "has claims", "gate decided"):
        assert (cells[stage].get("title") or "").strip()


def test_ac20_help_line_present(pages: dict[str, str]) -> None:
    dash = Tags(pages["dashboard"]).muted
    assert sum(1 for t in dash if t == help_text.BEST_STATE_HELP) == 3
    assert help_text.BEST_STATE_HELP in Tags(pages["hotel"]).muted


def test_ac20_state_headers_differ(pages: dict[str, str]) -> None:
    headers = [
        c
        for c in Tags(pages["dashboard"]).cells
        if c[0] == "th" and c[2] in {s.value for s in State}
    ]
    assert len(headers) == 3 * len(State)
    for start in range(0, len(headers), len(State)):
        titles = [h[1]["title"] for h in headers[start : start + len(State)]]
        assert len(set(titles)) == len(State)
        assert all(titles)


def test_no_javascript_added(pages: dict[str, str]) -> None:
    """Tooltips are plain `title` attributes: the pages carry only base.html's own scripts."""
    base = (Path(create_app.__code__.co_filename).parent / "templates" / "base.html").read_text()
    for html in pages.values():
        assert len([t for t, _ in Tags(html).tags if t == "script"]) == base.count("<script>")


def test_unknown_key_raises_in_strict_mode_only() -> None:
    with pytest.raises(KeyError):
        help_text.tip("nope", strict=True)
    assert help_text.tip("nope") == ""


def test_every_state_and_status_has_help() -> None:
    from nychotels.domain.models import HotelStatus

    for s in State:
        assert help_text.tip(f"state.{s.value}", strict=True)
    for h in HotelStatus:
        assert help_text.tip(f"status.{h.value}", strict=True)
