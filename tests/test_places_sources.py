"""Spec 15: parsers and literal slices, URL builders, `refresh_places`, freshness, per-host cap."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import respx
from helpers import q
from places_fakes import AS_OF, HOTEL, Osm, R, S, W, World, at, cfg
from source_fakes import FakeClock, make_fetcher
from sqlalchemy import Connection

from nychotels.domain.models import Geo
from nychotels.settings import load_places, load_settings
from nychotels.sources import places
from nychotels.sources.fetcher import FetchFailed
from nychotels.sources.places import (
    Group,
    PlacesSnapshots,
    SnapshotsMissing,
    dohmh_url,
    find_snapshots,
    literal_slice,
    nys_url,
    overpass_query,
    overpass_url,
    parse_dohmh,
    parse_nys,
    parse_overpass,
    parse_wikidata,
    refresh_places,
    wikidata_url,
)
from nychotels.sources.places import (
    load_places as load_extracts,
)
from nychotels.sources.snapshots import Snapshot

FIXTURES = Path(__file__).parent / "fixtures" / "places"
CSV = {"content-type": "text/csv; charset=utf-8"}
JSON = {"content-type": "application/json"}


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# ----------------------------------------------------------------------------- parsers
def test_dohmh_parser_reads_quoted_fields_blank_grade_and_blank_coordinates() -> None:
    rows = parse_dohmh(fixture("dohmh.csv"), 7)
    by = [(r.camis, r.name, r.grade, r.geo is None) for r in rows]
    assert by == [
        ("50000001", "JOE'S PIZZA", "A", False),
        ("50000001", "JOE'S PIZZA", "B", False),
        ("50000002", "CAFE, THE LITTLE", "", False),  # quoted comma; blank grade
        ("50000003", "NO COORDS DELI", "A", True),  # blank latitude, zero longitude
    ]
    assert rows[0].inspection_date == date(2026, 3, 4) and rows[0].snapshot_id == 7
    assert rows[2].cuisine == "Coffee/Tea"


def test_dohmh_parser_needs_its_columns() -> None:
    with pytest.raises(places.PlacesDataError):
        parse_dohmh("camis,dba\n1,X\n", 1)
    assert parse_dohmh("", 1) == []


def test_overpass_parser_reads_nodes_ways_relations_and_skips_unusable_elements() -> None:
    feats = parse_overpass(fixture("overpass.json"), 3)
    assert [f.ref for f in feats] == [
        "node/1001", "way/2002", "node/1003", "node/1004", "relation/3005", "node/1006",
    ]  # fmt: skip
    way = feats[1]
    assert (way.name, way.geo.lat, way.tags["amenity"]) == (
        "Little Cafe",
        40.7602,
        "cafe",
    )  # center
    assert feats[2].tags == {} and feats[2].name == ""  # no tags at all
    assert feats[3].name == ""  # tags but no name
    bad = '{"elements":[{"type":"node","id":1,"tags":{"name":"No Point"}},{"type":"x","id":2},7]}'
    assert parse_overpass(bad, 1) == []
    with pytest.raises(places.PlacesDataError):
        parse_overpass('{"remark":"runtime error"}', 1)


def test_wikidata_parser_reads_label_point_and_the_quote_span() -> None:
    item = parse_wikidata(fixture("wikidata_Q9100.json"), 4, "Q9100")
    assert (item.label, item.geo) == ("Fictional Museum", Geo(lat=40.7581, lng=-73.9871))
    assert item.quote is not None and item.quote.startswith('"en":{"language":"en"')
    assert item.quote.endswith('"longitude":-73.9871')
    no_point = '{"entities":{"Q1":{"labels":{"en":{"language":"en","value":"X"}}}}}'
    assert parse_wikidata(no_point, 4, "Q1").geo is None
    assert parse_wikidata("not json", 4, "Q1").label is None


def test_nys_parser_reads_the_point_and_skips_blank_ones() -> None:
    stores = parse_nys(fixture("nys.csv"), 5)
    assert [(s.license, s.name) for s in stores] == [("700001", "FICTIONAL GROCERY")]
    assert stores[0].geo == Geo(lat=40.757, lng=-73.9871)


def test_every_quote_is_a_literal_slice_of_its_snapshot() -> None:
    dohmh, overpass, wiki, nys = (
        fixture(n) for n in ("dohmh.csv", "overpass.json", "wikidata_Q9100.json", "nys.csv")
    )
    quotes = [(dohmh, r.line) for r in parse_dohmh(dohmh, 1)]
    quotes += [(overpass, f.quote) for f in parse_overpass(overpass, 1)]
    quotes += [(nys, s.quote) for s in parse_nys(nys, 1)]
    item = parse_wikidata(wiki, 1, "Q9100")
    assert item.quote is not None
    quotes.append((wiki, item.quote))
    assert len(quotes) == 4 + 6 + 1 + 1
    for body, quote in quotes:
        assert quote and quote in body and literal_slice(body, quote)
    assert not literal_slice(dohmh, "not in the file")


def test_generated_world_parses_back_to_the_same_records() -> None:
    world = World(
        dohmh=[R("1", "A, B", "Pizza", at(10))],
        food=[Osm(1, "A and B", at(12), {"amenity": "restaurant"}, type="way")],
        wikidata=[W("Q5", "X", at(5))],
        nys=[S("9", "STORE", at(7))],
    )
    data = world.parse()
    assert data.dohmh[0].name == "A, B" and data.osm_food[0].ref == "way/1"
    assert data.wikidata["Q5"].quote and data.nys[0].license == "9"


# ----------------------------------------------------------------------------- requests
def test_dohmh_url_pages_and_filters_manhattan_thirteen_months_back() -> None:
    url = dohmh_url(date(2026, 12, 2), 50_000)
    assert url.startswith("https://data.cityofnewyork.us/resource/43nn-pn8j.csv?")
    qs = parse_qs(urlsplit(url).query)
    assert qs["$limit"] == ["50000"] and qs["$offset"] == ["50000"]
    assert qs["$order"] == ["camis,inspection_date"]
    assert qs["$where"] == ["boro='Manhattan' AND inspection_date >= '2025-11-01T00:00:00'"]
    assert qs["$select"] == [places.DOHMH_COLUMNS]
    assert dohmh_url(date(2026, 12, 2), 0).endswith("&$offset=0")


def test_nys_url_filters_manhattan_by_county() -> None:
    qs = parse_qs(urlsplit(nys_url(100)).query)
    assert qs["$where"] == ["county='NEW YORK'"] and qs["$offset"] == ["100"]
    assert urlsplit(nys_url(0)).netloc == "data.ny.gov"


def test_overpass_query_uses_the_configured_tags_and_the_bbox() -> None:
    c = cfg()
    food = overpass_query(c, "food")
    assert '"amenity"~"^(bar|cafe|fast_food|pub|restaurant)$"' in food
    assert "[out:json]" in food and "out center tags;" in food
    assert "(40.6995,-74.02,40.883,-73.906)" in food
    assert '"tourism"~"^(attraction|gallery|museum)$"' in overpass_query(c, "attractions")
    assert '"shop"~"^(grocery|supermarket)$"' in overpass_query(c, "grocery")
    qs = parse_qs(urlsplit(overpass_url(c, "food")).query)
    assert qs["data"] == [food]
    assert overpass_url(c, "food").startswith("https://overpass-api.de/api/interpreter?data=")
    assert wikidata_url("Q9100") == "https://www.wikidata.org/wiki/Special:EntityData/Q9100.json"


# ----------------------------------------------------------------------------- refresh
def serve(mock: respx.MockRouter, world: World) -> dict[str, respx.Route]:
    """Routes for every dataset host, answering from a generated world."""
    from places_fakes import dohmh_csv, nys_csv, overpass_json, wikidata_json

    c = cfg()
    routes = {
        "dohmh": mock.get(url__startswith="https://data.cityofnewyork.us/resource/").respond(
            200, text=dohmh_csv(world.dohmh), headers=CSV
        ),
        "nys": mock.get(url__startswith="https://data.ny.gov/resource/").respond(
            200, text=nys_csv(world.nys), headers=CSV
        ),
    }
    groups: list[tuple[Group, list[Osm]]] = [
        ("food", world.food),
        ("attractions", world.attractions),
        ("grocery", world.grocery),
    ]
    for group, els in groups:
        routes[group] = mock.get(overpass_url(c, group)).respond(
            200, text=overpass_json(els), headers=JSON
        )
    for w in world.wikidata:
        routes[w.qid] = mock.get(wikidata_url(w.qid)).respond(
            200, text=wikidata_json(w), headers=JSON
        )
    return routes


def small_world() -> World:
    return World(
        dohmh=[R("1", "JOE'S PIZZA", "Pizza", at(100))],
        food=[Osm(1, "Joe's Pizza", at(104), {"amenity": "restaurant"})],
        attractions=[Osm(2, "Museum", at(90), {"tourism": "museum", "wikidata": "Q7"}),
                     Osm(3, "Bad", at(90), {"tourism": "museum", "wikidata": "q8"})],
        grocery=[Osm(4, "Corner Grocery", at(80), {"shop": "grocery"})],
        wikidata=[W("Q7", "Museum", at(92))],
        nys=[S("700", "CORNER GROCERY", at(82))],
    )  # fmt: skip


def go(db: Connection, tmp_path: Path, **kw: object):  # type: ignore[no-untyped-def]
    fetcher = make_fetcher(db, tmp_path, clock=FakeClock())

    async def run():  # type: ignore[no-untyped-def]
        try:
            return await refresh_places(fetcher, load_places(), load_settings().places, **kw)  # type: ignore[arg-type]
        finally:
            await fetcher.aclose()

    return fetcher, asyncio.run(run())


@respx.mock(assert_all_called=False)
def test_refresh_downloads_every_dataset_through_the_fetcher_then_skips_fresh(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    routes = serve(respx_mock, small_world())
    fetcher, first = go(db, tmp_path)
    assert [(d.name, d.status) for d in first.datasets] == [
        ("dohmh", "downloaded"), ("nys-retail-food", "downloaded"), ("osm-food", "downloaded"),
        ("osm-attractions", "downloaded"), ("wikidata", "downloaded"), ("osm-grocery", "downloaded"),
    ]  # fmt: skip
    assert not first.failed
    wiki = next(d for d in first.datasets if d.name == "wikidata")
    assert wiki.detail.startswith("1 items")  # only the valid Q7 is requested; "q8" is not
    assert routes["Q7"].call_count == 1
    assert all(r.call_count == 1 for k, r in routes.items())
    snaps = q(db, "SELECT count(*) FROM evidence.snapshots").scalar_one()
    assert snaps == 6

    _, again = go(db, tmp_path)  # a second run inside snapshot_max_age_days
    assert {d.status for d in again.datasets} == {"fresh"}
    assert all(r.call_count == 1 for r in routes.values())  # no new request
    assert q(db, "SELECT count(*) FROM evidence.snapshots").scalar_one() == 6

    _, forced = go(db, tmp_path, force=True)
    assert {d.status for d in forced.datasets} == {"downloaded"}
    assert all(r.call_count == 2 for r in routes.values())
    assert fetcher.store is not None


@respx.mock(assert_all_called=False)
def test_refresh_only_selects_the_two_families(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    routes = serve(respx_mock, small_world())
    _, report = go(db, tmp_path, only="dohmh")
    assert [d.name for d in report.datasets] == ["dohmh", "nys-retail-food"]
    assert routes["food"].call_count == 0 and routes["Q7"].call_count == 0
    _, report = go(db, tmp_path, only="osm")
    assert [d.name for d in report.datasets] == [
        "osm-food",
        "osm-attractions",
        "wikidata",
        "osm-grocery",
    ]
    assert routes["dohmh"].call_count == 1


@respx.mock(assert_all_called=False)
def test_refresh_pages_with_limit_and_offset(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from places_fakes import dohmh_csv

    monkeypatch.setattr(places, "PAGE_ROWS", 2)
    pages = {
        "0": dohmh_csv([R("1", "A", "Pizza", at(1)), R("2", "B", "Pizza", at(2))]),
        "2": dohmh_csv([R("3", "C", "Pizza", at(3))]),
    }
    seen: list[str] = []

    def answer(request):  # type: ignore[no-untyped-def]
        import httpx

        offset = parse_qs(request.url.query.decode())["$offset"][0]
        seen.append(offset)
        return httpx.Response(200, text=pages[offset], headers=CSV)

    respx_mock.get(url__startswith="https://data.cityofnewyork.us/resource/").mock(
        side_effect=answer
    )
    respx_mock.get(url__startswith="https://data.ny.gov/resource/").respond(
        200, text="county\n", headers=CSV
    )
    _, report = go(db, tmp_path, only="dohmh")
    dohmh = report.datasets[0]
    assert seen[:2] == ["0", "2"] and dohmh.snapshots == 2 and dohmh.status == "downloaded"


@respx.mock(assert_all_called=False)
def test_overpass_is_retried_and_a_failure_is_reported(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    from places_fakes import overpass_json

    c = cfg()
    calls = {"n": 0}

    def flaky(request):  # type: ignore[no-untyped-def]
        import httpx

        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(504, text="busy", headers=CSV)
        return httpx.Response(200, text=overpass_json([]), headers=JSON)

    respx_mock.get(overpass_url(c, "food")).mock(side_effect=flaky)
    respx_mock.get(overpass_url(c, "attractions")).respond(429, text="slow", headers=CSV)
    respx_mock.get(overpass_url(c, "grocery")).respond(200, text=overpass_json([]), headers=JSON)
    _, report = go(db, tmp_path, only="osm")
    status = {d.name: d.status for d in report.datasets}
    assert status["osm-food"] == "downloaded" and calls["n"] == 3
    assert status["osm-attractions"] == "failed" and report.failed


# ----------------------------------------------------------------------------- freshness
def set_age(db: Connection, days: int) -> None:
    q(db, "UPDATE evidence.snapshots SET retrieved_at = now() - make_interval(days => :d)", d=days)


@respx.mock(assert_all_called=False)
def test_find_snapshots_locates_the_set_and_refuses_a_stale_or_missing_one(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    serve(respx_mock, small_world())
    fetcher, _ = go(db, tmp_path)
    settings = load_settings().places
    assert (settings.snapshot_max_age_days, settings.snapshot_stale_days) == (80, 120)

    found = find_snapshots(fetcher.store, cfg(), settings)
    assert isinstance(found, PlacesSnapshots)
    assert (
        len(found.dohmh) == 1
        and len(found.nys) == 1
        and set(found.osm) == {"food", "attractions", "grocery"}
    )
    data = load_extracts(fetcher.store, found)
    assert [r.name for r in data.dohmh] == ["JOE'S PIZZA"] and set(data.wikidata) == {"Q7"}

    set_age(db, 119)
    assert isinstance(find_snapshots(fetcher.store, cfg(), settings), PlacesSnapshots)
    set_age(db, 121)
    stale = find_snapshots(fetcher.store, cfg(), settings)
    assert isinstance(stale, SnapshotsMissing) and "121 days old" in stale.problems[0]
    assert (
        find_snapshots(
            fetcher.store, cfg(), settings, now=datetime.now(UTC) - timedelta(days=30)
        ).__class__
        is PlacesSnapshots
    )  # type: ignore[comparison-overlap]


def test_find_snapshots_names_what_is_missing(db: Connection, tmp_path: Path) -> None:
    fetcher = make_fetcher(db, tmp_path)
    got = find_snapshots(fetcher.store, cfg(), load_settings().places)
    assert isinstance(got, SnapshotsMissing)
    assert got.problems[0].startswith("dohmh") and any("osm-food" in p for p in got.problems)


# ----------------------------------------------------------------------------- per-host cap
@respx.mock(assert_all_called=False)
def test_per_host_max_bytes_replaces_the_default(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    body = "x" * 3000
    respx_mock.get("https://data.cityofnewyork.us/resource/big.csv").respond(
        200, text=body, headers=CSV
    )
    respx_mock.get("https://big-test.com/robots.txt").respond(404)
    respx_mock.get("https://big-test.com/big.csv").respond(200, text=body, headers=CSV)
    fetch = load_settings().fetch.model_copy(update={"max_bytes": 1000})
    f = make_fetcher(db, tmp_path, fetch=fetch)
    open_data = asyncio.run(f.fetch("https://data.cityofnewyork.us/resource/big.csv"))
    other = asyncio.run(f.fetch("https://big-test.com/big.csv"))
    assert isinstance(open_data, Snapshot)  # the host's own cap (40 MB)
    assert isinstance(other, FetchFailed) and other.reason == "too_large"


def test_per_host_timeout_replaces_the_default(db: Connection, tmp_path: Path) -> None:
    f = make_fetcher(db, tmp_path)
    default = f.settings.timeout_s
    assert f._timeout("https://overpass-api.de/api/interpreter") == 180  # pyright: ignore[reportPrivateUsage]
    assert f._timeout("https://data.cityofnewyork.us/resource/x.csv") == 120  # pyright: ignore[reportPrivateUsage]
    assert f._timeout("https://example.com/") == default  # pyright: ignore[reportPrivateUsage]


def test_json_roundtrip_of_a_report_has_counts_only() -> None:
    rep = places.RefreshReport(
        datasets=[places.DatasetReport(name="x", status="fresh", snapshots=1)]
    )
    assert json.loads(rep.model_dump_json())["datasets"][0]["bytes"] == 0
    assert HOTEL.lat and AS_OF.year == 2026
