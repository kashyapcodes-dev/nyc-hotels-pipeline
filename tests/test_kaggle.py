"""Bulk import (spec 11): CSV parsing, polygon filter, dedupe, reverse geocoding, batches,
seed load with `--batch`, the `seed_batch` migration."""

from __future__ import annotations

import asyncio
import csv
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import respx
from conftest import db_url_for_tests, recreate_database
from helpers import q
from source_fakes import make_fetcher
from sqlalchemy import Connection, create_engine, text
from typer.testing import CliRunner

from nychotels.cli import app
from nychotels.domain.models import Geo, SeedHotel
from nychotels.settings import load_neighborhoods
from nychotels.sources import kaggle
from nychotels.sources.geocode import (
    ReverseHit,
    parse_reverse,
    reverse_geocode,
    reverse_url,
)
from nychotels.sources.kaggle import KaggleRow
from nychotels.sources.neighborhoods import NTA_FILE
from nychotels.store.db import MIGRATIONS_DIR, init_db
from nychotels.store.hotel_repo import HotelIdentity, HotelRepo

REPO = Path(__file__).resolve().parents[1]
M_PER_DEG_LAT = 6_371_008.8 * 3.141592653589793 / 180  # haversine radius in domain.fields
JSON = {"content-type": "application/json"}


def _row(name: str, lat: float, lng: float) -> KaggleRow:
    return KaggleRow(name=name, lat=lat, lng=lng)


def _north(lat: float, metres: float) -> float:
    return lat + metres / M_PER_DEG_LAT


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
def test_parsing_ignores_prose_columns(tmp_path: Path) -> None:
    path = tmp_path / "k.csv"
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["name", "starLevel", "latitude", "longitude", "description", "reviews"])
        w.writerow(["Fable Inn", "4.0", "40.756", "-73.986", "SECRET PROSE " * 5000, "R " * 9000])
        w.writerow(["No Coords Inn", "3", "", "-73.9", "x", "y"])
        w.writerow(["Text Coords Inn", "3", "north", "-73.9", "x", "y"])
        w.writerow(["", "3", "40.7", "-73.9", "x", "y"])
    rows, bad = kaggle.read_rows(path)
    assert bad == 3
    assert [r.model_dump() for r in rows] == [{"name": "Fable Inn", "lat": 40.756, "lng": -73.986}]


# --------------------------------------------------------------------------- #
# Polygon filter
# --------------------------------------------------------------------------- #
def _boundary_point() -> tuple[float, float]:
    data = json.loads(NTA_FILE.read_text())
    f = next(x for x in data["features"] if x["properties"]["ntaname"] == "Midtown-Times Square")
    lng, lat = f["geometry"]["coordinates"][0][0][0]
    return lat, lng


@pytest.mark.parametrize(
    ("point", "kept"),
    [
        ((40.7580, -73.9855), True),  # Times Square
        ((40.7447, -73.9485), False),  # Long Island City
        ((40.8270, -73.9100), False),  # Bronx
        ((40.7812, -73.9665), True),  # Central Park NTA, in midtown
        (_boundary_point(), True),  # on an NTA boundary
    ],
)
def test_polygon_filter(point: tuple[float, float], kept: bool) -> None:
    assert kaggle.in_active_neighborhood(_row("X", *point), load_neighborhoods()) is kept


def test_inactive_group_is_outside() -> None:
    configs = [c.model_copy(update={"active": c.slug != "midtown"}) for c in load_neighborhoods()]
    assert not kaggle.in_active_neighborhood(_row("X", 40.7580, -73.9855), configs)


# --------------------------------------------------------------------------- #
# Dedupe
# --------------------------------------------------------------------------- #
BASE = (40.7560, -73.9860)


def test_duplicate_of_existing_by_normalized_name() -> None:
    hotels = [HotelIdentity(name="The Fable Inn & Spa", geo=None)]
    assert kaggle.is_duplicate_of(_row("the fable inn and spa!", 40.8, -73.95), hotels)
    assert not kaggle.is_duplicate_of(_row("Fable Inn", *BASE), hotels)  # no geo: name only


@pytest.mark.parametrize(("metres", "dup"), [(49, True), (51, False)])
def test_duplicate_of_existing_by_distance(metres: float, dup: bool) -> None:
    hotels = [HotelIdentity(name="Fable Garden Inn", geo=Geo(lat=BASE[0], lng=BASE[1]))]
    row = _row("Fable Inn", _north(BASE[0], metres), BASE[1])
    assert kaggle.is_duplicate_of(row, hotels) is dup


def test_close_but_different_hotel_is_not_duplicate() -> None:
    hotels = [
        HotelIdentity(name="Hampton Inn New York Times Square", geo=Geo(lat=BASE[0], lng=BASE[1]))
    ]
    assert not kaggle.is_duplicate_of(
        _row("Motto by Hilton New York City Times Square", *BASE), hotels
    )
    assert not kaggle.is_duplicate_of(_row("Home2 Suites By Hilton Times Square", *BASE), hotels)


def test_rental_listing() -> None:
    assert kaggle.is_rental(_row("Nolita Modern 6 bedrooms 2 baths", *BASE))
    assert not kaggle.is_rental(_row("Aloft Manhattan Downtown - Financial District", *BASE))


@pytest.mark.parametrize(("metres", "dropped"), [(49, 1), (51, 0)])
def test_dedupe_in_csv_by_distance_keeps_first(metres: float, dropped: int) -> None:
    rows = [_row("Fable Inn", *BASE), _row("Fable Garden", _north(BASE[0], metres), BASE[1])]
    kept, n = kaggle.dedupe_in_csv(rows)
    assert n == dropped and kept[0].name == "Fable Inn" and len(kept) == 2 - dropped


def test_dedupe_in_csv_by_name() -> None:
    kept, n = kaggle.dedupe_in_csv([_row("Fable Inn", *BASE), _row("FABLE  INN", 40.80, -73.95)])
    assert n == 1 and [r.lat for r in kept] == [BASE[0]]


# --------------------------------------------------------------------------- #
# Reverse geocoding
# --------------------------------------------------------------------------- #
def _body(distance: float | None, label: str = "1 FABLE STREET, New York, NY, USA") -> dict:
    props: dict[str, object] = {"label": label, "postalcode": "10036"}
    if distance is not None:
        props["distance"] = distance
    return {"features": [{"geometry": {"coordinates": [-73.98601, 40.75602]}, "properties": props}]}


def test_reverse_url() -> None:
    url = reverse_url(40.7560016, -73.986)
    assert url.startswith("https://geosearch.planninglabs.nyc/v2/reverse?")
    assert "point.lat=40.756002" in url and "point.lon=-73.986000" in url
    assert "boundary.circle.radius=0.1" in url and "size=1" in url


def test_parse_reverse_hit() -> None:
    assert parse_reverse(_body(0.02)) == ReverseHit(
        label="1 FABLE STREET, New York, NY, USA",
        geo=Geo(lat=40.75602, lng=-73.98601),
        postal_code="10036",
    )


@pytest.mark.parametrize(
    "body",
    [
        {"features": []},
        _body(300.0, "New York, USA"),  # coarse fallback far away: radius ignored by Pelias
        _body(None),
        _body(0.02, label=""),
    ],
)
def test_parse_reverse_no_hit(body: dict) -> None:
    assert parse_reverse(body) is None


@pytest.mark.parametrize("body", [{}, {"features": [{}]}, {"features": [{"properties": 1}]}])
def test_parse_reverse_malformed_raises(body: dict) -> None:
    with pytest.raises((KeyError, TypeError, AttributeError)):
        parse_reverse(body)


@respx.mock(assert_all_called=False)
def test_reverse_geocode_through_fetcher(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    route = respx_mock.get(url__startswith="https://geosearch.planninglabs.nyc/v2/reverse")
    route.respond(200, json=_body(0.01), headers=JSON)
    f = make_fetcher(db, tmp_path)
    hit = asyncio.run(reverse_geocode(f, 40.756, -73.986))
    assert hit is not None and hit.label.startswith("1 FABLE STREET")
    assert asyncio.run(reverse_geocode(f, 40.756, -73.986)) == hit and route.call_count == 1
    route.respond(200, text="not json", headers=JSON)
    assert asyncio.run(reverse_geocode(f, 40.7, -73.9)) is None
    route.respond(500)
    assert asyncio.run(reverse_geocode(f, 40.71, -73.91)) is None


# --------------------------------------------------------------------------- #
# Batches
# --------------------------------------------------------------------------- #
def test_split_batches() -> None:
    assert [len(b) for b in kaggle.split_batches(list(range(60)), 26)] == [26, 26, 8]
    assert kaggle.split_batches([], 26) == []


def test_write_batches(tmp_path: Path) -> None:
    out = tmp_path / "kaggle"
    out.mkdir()
    (out / "batch-09.yaml").write_text("- stale\n")
    assert kaggle.write_batches([], out) == []
    assert list(out.iterdir()) == []
    seed = SeedHotel(name="Fable Inn", address="1 FABLE STREET", seed_geo=Geo(lat=40.7, lng=-73.9))
    paths = kaggle.write_batches([[seed], [seed.model_copy(update={"seed_geo": None})]], out)
    assert [p.name for p in paths] == ["batch-01.yaml", "batch-02.yaml"]
    assert "seed_geo" in paths[0].read_text() and "seed_geo" not in paths[1].read_text()


def test_kaggle_batches_are_gitignored() -> None:
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    for path in ("data/seed/kaggle/batch-01.yaml", "data/kaggle_hotel_data.csv"):
        done = subprocess.run(["git", "check-ignore", "-q", path], cwd=REPO, check=False)
        assert done.returncode == 0, f"{path} is not gitignored"
    rules = (REPO / ".gitignore").read_text().splitlines()
    assert "data/seed/kaggle/" in rules  # explicit, not only via data/


def test_hand_seed_still_valid() -> None:
    import yaml
    from pydantic import TypeAdapter

    raw = yaml.safe_load((REPO / "data" / "seed" / "hotels_20.yaml").read_text())
    seeds = TypeAdapter(list[SeedHotel]).validate_python(raw)
    assert len(seeds) == 20 and all(s.seed_geo is None for s in seeds)


# --------------------------------------------------------------------------- #
# Seed load and seed_batch
# --------------------------------------------------------------------------- #
def test_add_seeded_sets_batch_and_never_changes_existing(db: Connection) -> None:
    repo = HotelRepo(db)
    seed = SeedHotel(name="Fable Inn", address="1 Fable St", seed_geo=Geo(lat=40.75, lng=-73.98))
    first = repo.add_seeded(seed, "b1")
    q(db, "UPDATE core.hotels SET status = 'enriching' WHERE id = :h", h=first.id)
    again = repo.add_seeded(seed.model_copy(update={"name": "FABLE INN"}), "b2")
    assert first.created and not again.created and again.id == first.id
    row = q(
        db,
        "SELECT name, seed_batch, status, lat, lng FROM core.hotels WHERE id = :h",
        h=first.id,
    ).one()
    assert tuple(row) == ("Fable Inn", "b1", "enriching", None, None)


def test_add_seeded_rejects_bad_batch(db: Connection) -> None:
    with pytest.raises(ValueError, match="seed batch"):
        HotelRepo(db).add_seeded(SeedHotel(name="A", address="1 B St"), "B 1")


def test_seed_load_requires_valid_batch(tmp_path: Path) -> None:
    f = tmp_path / "s.yaml"
    f.write_text("- name: A\n  address: 1 B St\n")
    runner = CliRunner()
    missing = runner.invoke(app, ["seed", "load", str(f)])
    assert missing.exit_code == 2
    bad = runner.invoke(app, ["seed", "load", str(f), "--batch", "Batch_1"])
    assert bad.exit_code == 2 and "--batch must match" in bad.output


def test_migration_backfills_seed20(tmp_path: Path) -> None:
    before = tmp_path / "migrations"
    before.mkdir()
    for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if p.stem < "003":
            shutil.copy(p, before / p.name)
    engine = recreate_database(db_url_for_tests("_test_mig003"))
    try:
        init_db(engine, migrations_dir=before)
        with engine.begin() as c:
            q(
                c,
                "INSERT INTO core.hotels (slug, dedupe_key, name) VALUES ('old', 'old', 'Old')",
            )
        assert "003_seed_batch" in init_db(engine)
        with engine.begin() as c:
            assert q(c, "SELECT seed_batch FROM core.hotels").scalar_one() == "seed20"
            HotelRepo(c).add_seeded(SeedHotel(name="New", address="2 B St"))
            batches = {
                r.slug: r.seed_batch for r in q(c, "SELECT slug, seed_batch FROM core.hotels")
            }
        assert batches == {"old": "seed20", "new": None}  # backfill ran once, at migration
    finally:
        engine.dispose()
        url = db_url_for_tests("_test_mig003")
        admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
        admin.dispose()
