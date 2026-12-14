"""Spec 11, live ($0 LLM; network: GeoSearch reverse, ~1 req/s): convert the real local
Kaggle CSV against the 20 hand-seeded hotels in the per-test transaction (rolled back;
snapshots under tmp). Reports counts only."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml
from e2e.scenario_registry import E2ERun, scenario
from pydantic import TypeAdapter
from sqlalchemy import Connection

from nychotels.domain.models import SeedHotel
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.sources import kaggle
from nychotels.sources.fetcher import Fetcher
from nychotels.sources.kaggle import DropReason
from nychotels.sources.neighborhoods import seed_neighborhoods
from nychotels.sources.snapshots import SnapshotStore
from nychotels.store.hotel_repo import HotelRepo

REPO = Path(__file__).resolve().parents[3]
CSV = REPO / "data" / "kaggle_hotel_data.csv"
HAND_SEED = REPO / "data" / "seed" / "hotels_20.yaml"


@scenario("bulk_import_live", mode="live", est_cost_usd=0)
def test_bulk_import_live(db: Connection, tmp_path: Path, e2e: E2ERun) -> None:
    if not CSV.is_file():
        pytest.skip(f"{CSV.relative_to(REPO)} not present (local-only, never committed)")
    seed_neighborhoods(db)
    repo = HotelRepo(db)
    hand = TypeAdapter(list[SeedHotel]).validate_python(yaml.safe_load(HAND_SEED.read_text()))
    for s in hand:
        repo.add_seeded(s, "seed20")
    sources = load_sources()
    fetcher = Fetcher(SnapshotStore(db, sources, base_dir=tmp_path), load_settings().fetch, sources)

    async def go() -> kaggle.ConvertReport:
        try:
            _, report = await kaggle.convert(CSV, repo.identities(), load_neighborhoods(), fetcher)
            return report
        finally:
            await fetcher.aclose()

    report = asyncio.run(go())
    e2e.counts = {"kept": report.kept, **{r.value: n for r, n in report.dropped.items()}}
    assert report.total_rows == 124
    assert report.kept + sum(report.dropped.values()) == 124
    assert report.dropped[DropReason.OUTSIDE_ACTIVE_NEIGHBORHOODS] == 3
