"""Vendored open data: nearest station in both MTA datasets, NTA polygons, neighborhood seed."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers import make_claim, make_hotel, make_run, make_snapshot, q
from sqlalchemy import Connection

from nychotels.settings import NeighborhoodConfig, load_neighborhoods, load_sources
from nychotels.sources import neighborhoods, subway
from nychotels.sources.neighborhoods import neighborhood_for, nta_names, seed_neighborhoods
from nychotels.sources.snapshots import SnapshotStore
from nychotels.sources.subway import Dataset, nearest_station, walk_minutes

# (point, expected complex name, expected lines) — the same in both datasets.
KNOWN = [
    (
        (40.75800, -73.98550),  # Times Square
        "42 St-Port Authority Bus Terminal / Times Sq-42 St",
        ("1", "2", "3", "7", "A", "C", "E", "N", "Q", "R", "S", "W"),
    ),
    ((40.74970, -73.98770), "34 St-Herald Sq", ("B", "D", "F", "M", "N", "Q", "R", "W")),
    ((40.75270, -73.97720), "Grand Central-42 St", ("4", "5", "6", "7", "S")),
    # Q and A call here only late at night; a few such trips run past 06:00.
    ((40.759901, -73.984139), "49 St", ("N", "R", "W")),
    ((40.762456, -73.985984), "50 St", ("C", "E")),
]


@pytest.mark.parametrize("dataset", list(Dataset))
@pytest.mark.parametrize(("point", "name", "lines"), KNOWN)
def test_nearest_station_known_points(
    dataset: Dataset, point: tuple[float, float], name: str, lines: tuple[str, ...]
) -> None:
    st = nearest_station(*point, dataset)
    assert st.name == name
    assert st.lines == lines
    assert st.distance_m < 300
    assert st.walk_minutes == walk_minutes(st.distance_m)


def test_walk_minutes_formula() -> None:
    assert walk_minutes(0) == 0
    assert walk_minutes(400) == 7  # ceil(400 * 1.3 / 80) = ceil(6.5)
    assert walk_minutes(80 / 1.3) == 1


@pytest.mark.parametrize(
    ("point", "nta", "slug"),
    [
        ((40.75800, -73.98550), "Midtown-Times Square", "midtown"),
        ((40.76010, -73.99540), "Hell's Kitchen", "midtown"),
        ((40.73080, -73.99750), "Greenwich Village", "west-village"),
        ((40.78120, -73.96650), "Central Park", "midtown"),
        ((40.79300, -73.92300), "Randall's Island", None),  # Manhattan, excluded
    ],
)
def test_polygon_inside(point: tuple[float, float], nta: str, slug: str | None) -> None:
    match = neighborhood_for(*point)
    assert match is not None
    assert (match.nta_name, match.slug) == (nta, slug)


@pytest.mark.parametrize(
    "point",
    [
        (40.67820, -73.94420),  # Brooklyn: outside the vendored Manhattan NTAs
        (40.70500, -74.02500),  # Upper Bay water between Manhattan and Jersey City
        (51.50740, -0.12780),  # London
    ],
)
def test_polygon_outside(point: tuple[float, float]) -> None:
    assert neighborhood_for(*point) is None


def test_configured_nta_names_exist() -> None:
    configured = {n for c in load_neighborhoods() for n in c.nta_names}
    assert configured <= nta_names()


def test_every_manhattan_nta_in_exactly_one_group_or_excluded() -> None:
    groups = load_neighborhoods()
    assert len(groups) == 11 and all(g.active for g in groups)
    for name in nta_names():
        owners = [g.slug for g in groups if name in g.nta_names]
        if name in neighborhoods.EXCLUDED_NTAS:
            assert owners == [], name
        else:
            assert len(owners) == 1, (name, owners)
    assert nta_names() >= neighborhoods.EXCLUDED_NTAS


OLD_MIDTOWN = NeighborhoodConfig(
    slug="midtown",
    name="Midtown",
    active=True,
    nta_names=[
        "Midtown-Times Square",
        "Midtown South-Flatiron-Union Square",
        "East Midtown-Turtle Bay",
        "Murray Hill-Kips Bay",
        "Hell's Kitchen",
    ],
)


def test_new_config_keeps_midtown_id_and_claims(db: Connection) -> None:
    old = seed_neighborhoods(db, [OLD_MIDTOWN])
    h = make_hotel(db, "kept-hotel", "published")
    q(db, "UPDATE core.hotels SET neighborhood_id = :n WHERE id = :h", n=old["midtown"], h=h)
    claim = make_claim(
        db,
        h,
        make_run(db, "system", h),
        make_snapshot(db, "https://nta.example/x", "nta.example", "government", 1),
        attribute="neighborhood_id",
        value=old["midtown"],
        status="accepted",
    )
    before = q(
        db, "SELECT value, status, confidence FROM evidence.claims WHERE id = :c", c=claim
    ).one()

    new = seed_neighborhoods(db)
    assert new["midtown"] == old["midtown"]
    assert len(new) == 11 and len(set(new.values())) == 11
    after = q(
        db, "SELECT value, status, confidence FROM evidence.claims WHERE id = :c", c=claim
    ).one()
    assert tuple(after) == tuple(before)
    nb = q(db, "SELECT neighborhood_id, status FROM core.hotels WHERE id = :h", h=h).one()
    assert tuple(nb) == (old["midtown"], "published")


def test_seed_neighborhoods_idempotent(db: Connection) -> None:
    ids = seed_neighborhoods(db)
    assert seed_neighborhoods(db) == ids
    row = q(db, "SELECT name, is_active FROM core.neighborhoods WHERE slug = 'midtown'").one()
    assert (row.name, row.is_active) == ("Midtown", True)


def test_datasets_registered_as_snapshots_on_own_domains(db: Connection, tmp_path: Path) -> None:
    store = SnapshotStore(db, load_sources(), base_dir=tmp_path)
    snaps = subway.register_datasets(store)
    nta = neighborhoods.register_dataset(store)
    assert {ds: (s.domain, s.trust_tier) for ds, s in snaps.items()} == {
        Dataset.STATIONS: ("ny.gov", 1),
        Dataset.GTFS: ("mta.info", 1),
    }
    assert (nta.domain, nta.trust_tier) == ("cityofnewyork.us", 1)
    assert subway.register_datasets(store) == {
        ds: s.model_copy(update={"cached": True}) for ds, s in snaps.items()
    }
    assert "Times Sq-42 St" in store.text(snaps[Dataset.GTFS].id)
