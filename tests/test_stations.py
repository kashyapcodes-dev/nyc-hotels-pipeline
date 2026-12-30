"""The system step's three closest stations (issue #7): candidates, rows, claims, retirement."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import db_url_for_tests, recreate_database
from evidence_fakes import hotel
from harness_fakes import FakeLLM
from helpers import make_run, q
from refresh_fakes import gate_deps, published_hotel
from source_fakes import make_fetcher
from sqlalchemy import Connection, Engine

from nychotels.domain.models import Geo, PlaceKind
from nychotels.pipeline import gate
from nychotels.pipeline.claim_tally import ClaimTally
from nychotels.pipeline.roles import RunnerContext
from nychotels.pipeline.stations import record_stations
from nychotels.settings import load_neighborhoods, load_settings
from nychotels.sources import subway
from nychotels.sources.subway import station_candidates
from nychotels.store.db import init_db
from nychotels.store.hotel_repo import NearbyPlaceRepo

CHELSEA = Geo(lat=40.7448, lng=-73.9970)  # between the 7th and 8th Avenue "23 St" stations
TIMES_SQ = Geo(lat=40.75934, lng=-73.98612)
DOWNTOWN = Geo(lat=40.7075, lng=-74.0090)  # near Wall St: no station in common with TIMES_SQ


def test_candidates_are_the_closest_complexes_nearest_first() -> None:
    found = [c.station for c in station_candidates(TIMES_SQ, 3)]
    assert len({s.complex_id for s in found}) == 3
    assert [s.distance_m for s in found] == sorted(s.distance_m for s in found)
    assert found[0].name == "49 St"


def test_ac2_same_named_complexes_are_separate_candidates() -> None:
    found = station_candidates(CHELSEA, 3)
    names = [c.station.name for c in found]
    assert names.count("23 St") >= 2, names
    assert len({c.station.complex_id for c in found}) == 3


def test_each_candidate_is_checked_against_the_gtfs_complex_next_to_it() -> None:
    for c in station_candidates(CHELSEA, 3):
        nearby = subway.nearest_station(c.station.geo.lat, c.station.geo.lng, subway.Dataset.GTFS)
        assert c.check.complex_id == nearby.complex_id
        assert c.check.distance_m == pytest.approx(c.station.distance_m, abs=100)  # from the hotel


def test_an_equal_distance_is_broken_by_complex_id(monkeypatch: pytest.MonkeyPatch) -> None:
    stop = subway._Stop("A St", Geo(lat=40.75, lng=-73.98), frozenset("A"))
    complexes = tuple(subway._Complex(cid, (stop,)) for cid in ("20", "10", "30"))
    monkeypatch.setattr(subway, "_complexes", lambda _dataset: complexes)
    found = station_candidates(Geo(lat=40.751, lng=-73.98), 3)
    assert [c.station.complex_id for c in found] == ["10", "20", "30"]


def _record(db: Connection, tmp_path: Path, hid: uuid.UUID, point: Geo) -> ClaimTally:
    fetcher = make_fetcher(db, tmp_path)
    ctx = RunnerContext(
        conn=db,
        settings=load_settings(),
        neighborhoods=load_neighborhoods(),
        llm=FakeLLM([]),
        fetcher=fetcher,
        snapshots=fetcher.store,
    )
    tally = ClaimTally(ctx.recorder(), run_id=make_run(db, "system", hid))
    record_stations(db, fetcher.store, hid, point, tally)
    return tally


def _rows(db: Connection, hid: uuid.UUID) -> list[Any]:
    return list(
        q(
            db,
            "SELECT id, name, mta_complex_id, distance_m FROM core.nearby_places"
            " WHERE hotel_id = :h AND kind = 'subway_station'"
            " ORDER BY distance_m NULLS LAST, mta_complex_id",
            h=hid,
        )
    )


def _claims(db: Connection, hid: uuid.UUID) -> list[Any]:
    return list(
        q(
            db,
            "SELECT id, entity_id, attribute, status::text AS status, snapshot_id,"
            " evidence_excerpt FROM evidence.claims"
            " WHERE hotel_id = :h AND entity_type = 'nearby_place' ORDER BY id",
            h=hid,
        )
    )


def test_ac1_three_stations_with_supported_claims(db: Connection, tmp_path: Path) -> None:
    hid = hotel(db)
    tally = _record(db, tmp_path, hid, CHELSEA)
    rows = _rows(db, hid)
    wanted = [c.station for c in station_candidates(CHELSEA, 3)]
    assert [(r.mta_complex_id, r.name, float(r.distance_m)) for r in rows] == [
        (s.complex_id, s.name, s.distance_m) for s in wanted
    ]
    claims = _claims(db, hid)
    assert {(c.entity_id, c.attribute) for c in claims} == {
        (r.id, a) for r in rows for a in ("walk_minutes", "lines")
    }
    assert tally.written == 6 and not tally.rejections
    assert sum(tally.verdicts.values()) == 6
    assert all(c.snapshot_id and c.evidence_excerpt.count(",") > 3 for c in claims)


def test_a_rerun_adds_no_rows_or_claims(db: Connection, tmp_path: Path) -> None:
    hid = hotel(db)
    _record(db, tmp_path, hid, CHELSEA)
    before = _rows(db, hid), _claims(db, hid)
    assert _record(db, tmp_path, hid, CHELSEA).written == 0
    assert (_rows(db, hid), _claims(db, hid)) == before


def test_a_legacy_row_is_adopted_by_the_highest_ranked_same_name(
    db: Connection, tmp_path: Path
) -> None:
    hid = hotel(db)
    legacy = NearbyPlaceRepo(db).add_candidate(hid, PlaceKind.SUBWAY_STATION, "23 St")
    _record(db, tmp_path, hid, CHELSEA)
    rows = _rows(db, hid)
    assert len(rows) == 3
    assert next(r.id for r in rows if r.name == "23 St") == legacy


def test_a_station_that_left_is_retired_and_reused_on_return(
    db: Connection, tmp_path: Path
) -> None:
    hid = hotel(db)
    _record(db, tmp_path, hid, TIMES_SQ)
    first = {r.id for r in _rows(db, hid)}
    _record(db, tmp_path, hid, DOWNTOWN)
    gone = [r for r in _rows(db, hid) if r.id in first]
    assert [r.distance_m for r in gone] == [None] * 3
    assert {c.status for c in _claims(db, hid) if c.entity_id in first} == {"superseded"}

    _record(db, tmp_path, hid, TIMES_SQ)
    current = {r.id for r in _rows(db, hid) if r.distance_m is not None}
    assert current == first and len(_rows(db, hid)) == 6
    live = [c for c in _claims(db, hid) if c.status != "superseded"]
    assert len(live) == 6 and {c.entity_id for c in live} == first


@pytest.fixture
def station_engine() -> Iterator[Engine]:
    engine = recreate_database(db_url_for_tests("_stations"))
    init_db(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def test_ac9_after_the_gate_a_departed_station_is_in_no_public_view(
    station_engine: Engine, tmp_path: Path
) -> None:
    hid, _ids = published_hotel(station_engine, tmp_path)

    def move(point: Geo) -> tuple[list[str], list[str]]:
        """(station names in the public views, station names in public provenance)."""
        with station_engine.begin() as db:
            _record(db, tmp_path, hid, point)
        gate.evaluate(hid, gate_deps(station_engine))
        with station_engine.connect() as db:
            view = q(
                db,
                "SELECT nearest_subway, subway_stations FROM content.v_published_hotels"
                " WHERE id = :h",
                h=hid,
            ).one()
            provenance = q(
                db,
                "SELECT DISTINCT place_name FROM content.v_public_provenance"
                " WHERE hotel_id = :h AND entity_type = 'nearby_place'",
                h=hid,
            ).scalars()
            names = [s["name"] for s in view.subway_stations]
            assert view.nearest_subway["name"] == names[0]
            return names, sorted(provenance)

    before, _ = move(TIMES_SQ)
    after, listed = move(DOWNTOWN)
    assert after and not set(after) & set(before)
    assert not set(listed) & set(before)
    assert set(after) <= set(listed)
