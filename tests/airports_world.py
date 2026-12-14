"""Spec 16 test world: a committing throwaway database `<db>_airports` with two published fictional
hotels at the fixture coordinates, and per-test cleanup of `core.hotel_airport_access`."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from airports_fakes import POINTS, write_feeds
from conftest import db_url_for_tests, recreate_database
from room_fakes import FakeHotel, overlay, publish
from sqlalchemy import Engine, text

from nychotels.store.db import init_db, make_engine

HARBOR = FakeHotel("harbor-hotel", "Harbor Hotel", "40 West 30th Street", "harborhotel.example")
LANTERN = FakeHotel("lantern-hotel", "Lantern Hotel", "50 West 31st Street", "lanternhotel.example")
SOURCES = overlay(HARBOR.host, LANTERN.host)
NOW = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:

    url = db_url_for_tests("_airports")
    eng = recreate_database(url)
    init_db(eng)
    tmp = tmp_path_factory.mktemp("airports")
    ids = {
        "harbor": publish(eng, tmp, HARBOR, SOURCES, geo_point=POINTS["harbor"]),
        "lantern": publish(eng, tmp, LANTERN, SOURCES, geo_point=POINTS["lantern"]),
    }
    yield {
        "engine": eng,
        "ids": ids,
        "tmp": tmp,
        "url": url.render_as_string(hide_password=False),
        "make": make_engine,
    }
    eng.dispose()


@pytest.fixture
def airports_db(world: dict[str, Any]) -> Iterator[Engine]:
    eng: Engine = world["engine"]
    with eng.begin() as c:
        c.execute(text("DELETE FROM core.hotel_airport_access"))
    yield eng
    with eng.begin() as c:
        c.execute(text("DELETE FROM core.hotel_airport_access"))


@pytest.fixture
def feeds_dir(tmp_path: Path) -> Path:
    return write_feeds(tmp_path / "routing")
