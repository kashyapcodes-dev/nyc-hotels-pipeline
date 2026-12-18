"""Spec 3 (AC-18, AC-19): overview graphs next to the tables, same numbers and links."""

from __future__ import annotations

import re
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from test_admin_list import listed
from test_admin_overview import Numbers, make_client, make_engine_with, page


@pytest.fixture(scope="module")
def engine() -> Iterator[Engine]:
    eng = make_engine_with("_graphs", seeded=True)
    yield eng
    eng.dispose()


@pytest.fixture(scope="module")
def empty_engine() -> Iterator[Engine]:
    eng = make_engine_with("_graphs_empty", seeded=False)
    yield eng
    eng.dispose()


@pytest.fixture
def client(engine: Engine, tmp_path: Path) -> TestClient:
    return make_client(engine, tmp_path)


IDS = ["funnel", "statuses", "hotel-attributes", "rooms", "places"]


class Segments(HTMLParser):
    """`(href, number)` of every linked segment, and each svg's title/desc presence."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.links: list[tuple[str, int]] = []
        self.unlinked = 0
        self.svgs = 0
        self.titled = 0
        self.described = 0
        self._href: str | None = None
        self._in: str | None = None
        self._text = ""
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "svg":
            self.svgs += 1
        if tag == "a" and (a.get("href") or "").startswith("/hotels"):
            self._href = a.get("href")
        if tag == "title" and (a.get("id") or "").endswith("-t"):
            self.titled += 1
        if tag == "desc" and (a.get("id") or "").endswith("-d"):
            self.described += 1
        if tag == "title":
            self._in, self._text = tag, ""

    def handle_data(self, data: str) -> None:
        if self._in:
            self._text += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._in:
            m = re.search(r": (\d+)$", self._text)
            if self._href and m:
                self.links.append((self._href, int(m.group(1))))
            elif m:
                self.unlinked += 1
            self._in = None
        if tag == "a":
            self._href = None


def svgs(html: str) -> list[str]:
    return re.findall(r"<svg.*?</svg>", html, re.S)


@pytest.mark.parametrize("batch", ["", "b1", "b2", "_none"])
def test_ac18_ac19_segments_match_table_cells_and_lists(client: TestClient, batch: str) -> None:
    html = page(client, batch=batch)
    segs = Segments("".join(svgs(html)))
    assert segs.links
    cells = Numbers(html).found  # (href, n) of the table cells
    for href, n in segs.links:
        params = {k: v[0] for k, v in parse_qs(urlsplit(href).query).items()}
        assert params.get("batch", "") == batch, href
        assert (href, n) in cells, href  # same link, same number as a table cell
        assert len(listed(client, **params)) == n, href


@pytest.mark.parametrize("batch", ["", "b1", "_none"])
def test_ac18_every_nonzero_table_link_has_a_segment(client: TestClient, batch: str) -> None:
    html = page(client, batch=batch)
    segs = {(h, n) for h, n in Segments("".join(svgs(html))).links}
    tables = "".join(html.split(f'<section id="{i}">')[1].split("</section>")[0] for i in IDS[:3])
    for href, n in Numbers(tables).found:
        if n:
            assert (href, n) in segs, href


def test_ac18_svgs_have_title_and_desc_and_tables_remain(client: TestClient) -> None:
    html = page(client)
    figures = svgs(html)
    assert len(figures) == 5
    for fig in figures:
        assert "<title" in fig and "<desc" in fig
    for i in IDS:
        section = html.split(f'<section id="{i}">')[1].split("</section>")[0]
        assert "<svg" in section and "<table" in section
    assert html.count("<script") == page(client, batch="b1").count("<script")


def test_ac18_room_and_place_segments_have_no_links(client: TestClient) -> None:
    html = page(client)
    for i in ("rooms", "places"):
        section = html.split(f'<section id="{i}">')[1].split("</section>")[0]
        assert "<a " not in "".join(svgs(section))


def test_ac18_empty_database_says_no_data_yet(empty_engine: Engine, tmp_path: Path) -> None:
    html = page(make_client(empty_engine, tmp_path))
    assert html.count("no data yet") == 5
