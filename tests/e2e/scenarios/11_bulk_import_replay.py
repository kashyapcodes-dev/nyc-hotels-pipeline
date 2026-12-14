"""Spec 11, replay: synthetic Kaggle-shaped CSV -> convert -> load, offline.

Recorded GeoSearch reverse responses (fictional addresses) are served by respx; the database
is the per-test transaction (rolled back). Checks drop reasons, dedupe, `seed_batch` values
and that the 20 hand-seeded hotels are untouched.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import respx
import yaml
from e2e.scenario_registry import E2ERun, scenario
from helpers import q
from pydantic import TypeAdapter
from source_fakes import make_fetcher
from sqlalchemy import Connection

from nychotels.domain.models import SeedHotel
from nychotels.settings import load_neighborhoods
from nychotels.sources import kaggle
from nychotels.sources.kaggle import DropReason
from nychotels.sources.neighborhoods import seed_neighborhoods
from nychotels.store.hotel_repo import HotelRepo

REPO = Path(__file__).resolve().parents[3]
FIXTURES = REPO / "tests" / "fixtures" / "kaggle"
HAND_SEED = REPO / "data" / "seed" / "hotels_20.yaml"
REVERSE = json.loads((FIXTURES / "reverse.json").read_text())
EDISON = (40.75934, -73.98612)  # a projected point for one hand-seeded hotel


def _recorded(request: httpx.Request) -> httpx.Response:
    params = parse_qs(request.url.query.decode())
    key = f"{params['point.lat'][0]},{params['point.lon'][0]}"
    if key not in REVERSE:
        return httpx.Response(404)
    return httpx.Response(200, json=REVERSE[key], headers={"content-type": "application/json"})


def _baseline(db: Connection) -> list[tuple[str, str, str | None, str | None]]:
    return [
        tuple(r)
        for r in q(
            db,
            "SELECT slug, name, seed_address, seed_batch FROM core.hotels"
            " WHERE seed_batch = 'seed20' ORDER BY slug",
        )
    ]


@scenario("bulk_import_replay", mode="replay")
@respx.mock(assert_all_called=False)
def test_bulk_import_replay(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path, e2e: E2ERun
) -> None:
    respx_mock.get(url__startswith="https://geosearch.planninglabs.nyc/v2/reverse").mock(
        side_effect=_recorded
    )
    seed_neighborhoods(db)
    hand = TypeAdapter(list[SeedHotel]).validate_python(yaml.safe_load(HAND_SEED.read_text()))
    repo = HotelRepo(db)
    for s in hand:
        repo.add_seeded(s, "seed20")
    q(
        db,
        "UPDATE core.hotels SET lat = :lat, lng = :lng WHERE slug = 'hotel-edison'",
        lat=EDISON[0],
        lng=EDISON[1],
    )
    before = _baseline(db)
    assert len(before) == 20

    fetcher = make_fetcher(db, tmp_path / "snapshots")

    async def go() -> tuple[list[list[SeedHotel]], kaggle.ConvertReport]:
        try:
            return await kaggle.convert(
                FIXTURES / "hotels.csv", repo.identities(), load_neighborhoods(), fetcher, 2
            )
        finally:
            await fetcher.aclose()

    batches, report = asyncio.run(go())
    paths = kaggle.write_batches(batches, tmp_path / "out")

    assert report.total_rows == 12
    assert report.dropped == {
        DropReason.BAD_ROW: 1,
        DropReason.OUTSIDE_ACTIVE_NEIGHBORHOODS: 2,
        DropReason.DUPLICATE_OF_SEED: 1,
        DropReason.DUPLICATE_IN_CSV: 1,
        DropReason.NO_REVERSE_GEOCODE_HIT: 1,
        DropReason.RENTAL_LISTING: 1,
    }
    assert report.kept == 5 and report.kept + sum(report.dropped.values()) == report.total_rows
    assert report.batches == {
        "batch-01.yaml": ["copperleaf-inn", "harborview-suites"],
        "batch-02.yaml": ["gaslight-house", "belvedere-fictional-lodge"],
        "batch-03.yaml": ["lenox-fictional-rooms"],
    }
    assert [p.name for p in paths] == list(report.batches)

    # hints only: no prose, no Kaggle-only columns in the batches or the report
    out_text = "".join(p.read_text() for p in paths) + report.model_dump_json()
    for leak in ("FIXTURE PROSE", "FIXTURE REVIEW", "Fictional Label", "900000", "starLevel"):
        assert leak not in out_text
    first = yaml.safe_load(paths[0].read_text())[0]
    assert first == {
        "name": "Copperleaf Inn",
        "address": "100 FICTION AVENUE, New York, NY, USA",
        "seed_geo": {"lat": 40.756, "lng": -73.986},
    }

    for i, path in enumerate(paths[:2], start=1):
        seeds = TypeAdapter(list[SeedHotel]).validate_python(yaml.safe_load(path.read_text()))
        for s in seeds:
            assert repo.add_seeded(s, f"b{i}").created
    # reloading batch 1 under another tag changes nothing
    again = TypeAdapter(list[SeedHotel]).validate_python(yaml.safe_load(paths[0].read_text()))
    assert not any(repo.add_seeded(s, "b9").created for s in again)

    batches_by_slug = {
        r.slug: r.seed_batch
        for r in q(db, "SELECT slug, seed_batch FROM core.hotels WHERE seed_batch <> 'seed20'")
    }
    assert batches_by_slug == {
        "copperleaf-inn": "b1",
        "harborview-suites": "b1",
        "gaslight-house": "b2",
        "belvedere-fictional-lodge": "b2",
    }
    # load never writes seed_geo or projected columns, and runs no pipeline
    projected = q(
        db,
        "SELECT count(*) FROM core.hotels WHERE seed_batch LIKE 'b%'"
        " AND (lat IS NOT NULL OR neighborhood_id IS NOT NULL OR status <> 'discovered')",
    ).scalar_one()
    assert projected == 0
    assert q(db, "SELECT count(*) FROM pipeline.tasks").scalar_one() == 0
    assert _baseline(db) == before

    e2e.counts = {"kept": report.kept, **{r.value: n for r, n in report.dropped.items()}}
