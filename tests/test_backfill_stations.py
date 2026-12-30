"""Issue #7 AC-6 to AC-8: the free station backfill, on legacy-shaped published hotels."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import db_url_for_tests, recreate_database
from helpers import make_run, q
from refresh_fakes import GEO, Station, gate_deps, published_hotel
from sqlalchemy import Engine
from test_review import REVIEWER, TAG, one, rows

from nychotels.domain.models import Geo, ReviewReason
from nychotels.pipeline import review, stations
from nychotels.pipeline.review import ReviewDeps
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.sources.subway import DATASETS, Candidate, Dataset, station_candidates
from nychotels.store.db import init_db
from nychotels.store.review_repo import ReviewRepo

HOTEL_POINT = Geo(lat=float(GEO["lat"]), lng=float(GEO["lng"]))  # type: ignore[arg-type]


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests("_backfill_stations"))
    init_db(eng)
    yield eng
    eng.dispose()


def legacy(candidate: Candidate) -> Station:
    """The row and claims the old system step made for this station."""
    record, check = (
        stations.csv_record(DATASETS[ds].path.read_text(encoding="utf-8"), stop.geo)
        for ds, stop in zip((Dataset.STATIONS, Dataset.GTFS), candidate, strict=True)
    )
    assert record and check
    s = candidate.station
    return Station(s.name, record, check, s.walk_minutes, s.lines)


def full_column_row(candidate: Candidate) -> str:
    """The stop's row as the dataset file had it before it was cut to six columns: more
    columns, in another order, than today's."""
    s, geo = candidate.station, candidate.station.geo
    return (
        f"R15,{s.complex_id},{s.complex_id},BMT,Broadway,{s.name},M,{' '.join(s.lines)},Subway,"
        f"{geo.lat},{geo.lng},Uptown,Downtown,1,,,POINT ({geo.lng} {geo.lat})"
    )


def legacy_hotel(
    engine: Engine, tmp_path: Path, rank: int = 1, *, old_rows: bool = False
) -> tuple[uuid.UUID, dict[str, uuid.UUID]]:
    """Published on the station at `rank` alone, with a summary published afterwards."""
    candidate = station_candidates(HOTEL_POINT, 3)[rank - 1]
    near = legacy(candidate)
    if old_rows:
        near = replace(near, record=full_column_row(candidate))
    hid, ids = published_hotel(engine, tmp_path, near=near)
    with engine.begin() as db:
        q(
            db,
            "INSERT INTO content.hotel_summaries (hotel_id, version, status, headline, body_md,"
            " template_version, agent_run_id) VALUES (:h, 1, 'published', 'H', 'B', 't', :r)",
            h=hid,
            r=make_run(db, "summarizer", hid),
        )
    return hid, ids


def run(engine: Engine, tmp_path: Path) -> stations.BackfillReport:
    return stations.backfill(gate_deps(engine), snapshot_dir=tmp_path)


def everything(engine: Engine) -> dict[str, list[Any]]:
    """Every row of every table."""
    tables = rows(
        engine,
        "SELECT schemaname, tablename FROM pg_tables"
        " WHERE schemaname NOT IN ('pg_catalog', 'information_schema') ORDER BY 1, 2",
    )
    return {
        f"{s}.{t}": rows(engine, f'SELECT to_jsonb(x)::text FROM "{s}"."{t}" x ORDER BY 1')
        for s, t in tables
    }


def published(engine: Engine) -> tuple[Any, ...]:
    """(status, nearest_subway, subway_stations) of the one hotel."""
    return rows(
        engine,
        "SELECT h.status::text, v.nearest_subway, v.subway_stations FROM core.hotels h"
        " LEFT JOIN content.v_published_hotels v ON v.id = h.id",
    )[0]


def closest_claims(engine: Engine) -> list[tuple[Any, ...]]:
    """Every column of every claim on the legacy station."""
    return rows(
        engine,
        "SELECT to_jsonb(c)::text FROM evidence.claims c WHERE c.entity_id = ("
        " SELECT id FROM core.nearby_places WHERE kind = 'subway_station'"
        " ORDER BY created_at, distance_m LIMIT 1) ORDER BY 1",
    )


def untouched_by_models(engine: Engine) -> list[tuple[Any, ...]]:
    """What the backfill must not move: model runs, the summary queue, review items."""
    return rows(
        engine,
        "SELECT (SELECT count(*) FROM pipeline.agent_runs WHERE model <> 'none'),"
        " (SELECT count(*) FROM pipeline.v_queue_summary),"
        " (SELECT jsonb_agg(to_jsonb(r))::text FROM pipeline.review_queue r)",
    )


def test_ac6_ac7_a_published_hotel_gains_its_stations(engine: Engine, tmp_path: Path) -> None:
    legacy_hotel(engine, tmp_path)
    status, nearest, listed = published(engine)
    assert len(listed) == 1
    claims, others = closest_claims(engine), untouched_by_models(engine)

    report = run(engine, tmp_path)

    assert (report.recorded, report.skipped, report.left) == (["hotel-edison"], [], [])
    after = published(engine)
    assert status == "published" and after[:2] == (status, nearest)
    wanted = [c.station.name for c in station_candidates(HOTEL_POINT, 3)]
    assert [s["name"] for s in after[2]] == wanted
    assert closest_claims(engine) == claims
    assert untouched_by_models(engine) == others
    assert rows(engine, "SELECT 1 FROM pipeline.v_queue_summary") == []


def test_ac6_a_human_accepted_closest_claim_stays(engine: Engine, tmp_path: Path) -> None:
    hid, _ = legacy_hotel(engine, tmp_path)
    claim = one(engine, "SELECT id FROM evidence.claims WHERE attribute = 'lines'")
    with engine.begin() as db:
        item = ReviewRepo(db).add(hid, ReviewReason.CONFLICT, claim, {"attribute": "lines"})
    deps = ReviewDeps(
        engine=engine,
        settings=load_settings(),
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
        reviewer_id=REVIEWER,
        snapshot_dir=tmp_path,
    )
    asyncio.run(review.approve(deps, item, claim, TAG))
    human = (
        "SELECT count(*) FROM evidence.claims WHERE agent_run_id IS NULL AND status = 'accepted'"
    )
    assert one(engine, human) == 1
    claims, before = closest_claims(engine), published(engine)

    assert run(engine, tmp_path).recorded == ["hotel-edison"]

    assert closest_claims(engine) == claims
    assert published(engine)[:2] == before[:2]
    assert len(published(engine)[2]) == 3


def test_ac8_a_second_run_changes_nothing(engine: Engine, tmp_path: Path) -> None:
    legacy_hotel(engine, tmp_path)
    run(engine, tmp_path)
    before = everything(engine)

    report = run(engine, tmp_path)

    assert (report.recorded, report.skipped, report.left) == ([], ["hotel-edison"], [])
    assert everything(engine) == before


def test_a_hotel_published_on_another_station_is_left_and_reported(
    engine: Engine, tmp_path: Path
) -> None:
    legacy_hotel(engine, tmp_path, rank=2)
    before = everything(engine)

    report = run(engine, tmp_path)

    assert [slug for slug, _ in report.left] == ["hotel-edison"]
    assert "not the computed closest" in report.left[0][1]
    assert everything(engine) == before


def test_a_stale_hotel_the_gate_would_change_is_rolled_back_and_reported(
    engine: Engine, tmp_path: Path
) -> None:
    legacy_hotel(engine, tmp_path)
    with engine.begin() as db:
        for table, column in (("claims", "observed_at"), ("verifications", "created_at")):
            q(db, f"UPDATE evidence.{table} SET {column} = now() - interval '400 days'")
    before = everything(engine)

    report = run(engine, tmp_path)

    assert [slug for slug, _ in report.left] == ["hotel-edison"]
    assert report.left[0][1].startswith("gate refused")
    assert everything(engine) == before


@pytest.mark.parametrize(("rank", "recorded"), [(1, ["hotel-edison"]), (2, [])])
def test_ac6_a_quote_from_the_old_dataset_file_is_matched_by_its_stop(
    engine: Engine, tmp_path: Path, rank: int, recorded: list[str]
) -> None:
    legacy_hotel(engine, tmp_path, rank, old_rows=True)

    report = run(engine, tmp_path)

    assert report.recorded == recorded
    assert [slug for slug, _ in report.left] == ([] if recorded else ["hotel-edison"])
