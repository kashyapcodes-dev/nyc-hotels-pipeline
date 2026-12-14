"""Geocoders (recorded responses via respx) and the fixture search tool."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

import respx
from anthropic.types.beta import BetaToolUseBlock
from source_fakes import make_fetcher
from sqlalchemy import Connection

from nychotels.harness.tools import ToolContext, ToolRegistry
from nychotels.sources.geocode import Geocode, GeocodeMiss, GeoSearch, Nominatim, distance_m
from nychotels.sources.search import FixtureSearch, SearchResult, search_tool

ADDRESS = "228 W 47th St, New York, NY 10036"
JSON = {"content-type": "application/json"}
GEOSEARCH_BODY = {
    "features": [
        {
            "geometry": {"type": "Point", "coordinates": [-73.98612, 40.75934]},
            "properties": {
                "label": "228 West 47 Street, Manhattan, New York, NY, USA",
                "postalcode": "10036",
            },
        }
    ]
}
NOMINATIM_BODY = [
    {
        "lat": "40.7594740",
        "lon": "-73.9862310",
        "display_name": "Hotel Edison, 228, West 47th Street",
    }
]


@respx.mock(assert_all_called=False)
def test_both_geocoders_snapshot_and_agree(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    gs = respx_mock.get(url__startswith="https://geosearch.planninglabs.nyc/v2/search").respond(
        200, json=GEOSEARCH_BODY, headers=JSON
    )
    respx_mock.get(url__startswith="https://nominatim.openstreetmap.org/search").respond(
        200, json=NOMINATIM_BODY, headers=JSON
    )
    f = make_fetcher(db, tmp_path)

    async def go() -> tuple[object, object, object]:
        return (
            await GeoSearch(f).geocode(ADDRESS),
            await Nominatim(f).geocode(ADDRESS),
            await GeoSearch(f).geocode(ADDRESS),
        )

    a, b, again = asyncio.run(go())
    assert isinstance(a, Geocode) and isinstance(b, Geocode) and isinstance(again, Geocode)
    assert (a.geo.lat, a.geo.lng, a.postal_code) == (40.75934, -73.98612, "10036")
    assert f.store.get(a.snapshot_id).domain == "planninglabs.nyc"
    assert f.store.get(b.snapshot_id).domain == "openstreetmap.org"
    assert distance_m(a, b) < 50
    assert again.cached and again.snapshot_id == a.snapshot_id and gs.call_count == 1
    assert "text=228+W+47th+St" in str(gs.calls.last.request.url)


@respx.mock(assert_all_called=False)
def test_geocoder_miss(respx_mock: respx.MockRouter, db: Connection, tmp_path: Path) -> None:
    respx_mock.get(url__startswith="https://nominatim.openstreetmap.org/search").respond(
        200, json=[], headers=JSON
    )
    respx_mock.get(url__startswith="https://geosearch.planninglabs.nyc/v2/search").respond(500)
    f = make_fetcher(db, tmp_path)
    nom = asyncio.run(Nominatim(f).geocode("nowhere"))
    gs = asyncio.run(GeoSearch(f).geocode("nowhere"))
    assert isinstance(nom, GeocodeMiss) and nom.reason == "no_match" and nom.snapshot_id
    assert isinstance(gs, GeocodeMiss) and gs.reason == "http_status"


FIXTURES = {
    "Hotel Edison official site": [
        SearchResult(
            url="https://www.edisonhotelnyc.com/",
            title="Hotel Edison",
            snippet="Times Square hotel",
        )
    ],
    "Hotel Edison": [SearchResult(url="https://en.wikipedia.org/wiki/Hotel_Edison", title="Wiki")],
}


def test_fixture_search_matching() -> None:
    s = FixtureSearch(FIXTURES)
    exact = asyncio.run(s.search("hotel edison OFFICIAL site", max_results=5))
    assert [r.url for r in exact] == ["https://www.edisonhotelnyc.com/"]
    partial = asyncio.run(s.search("Hotel Edison NYC address", max_results=5))
    assert [r.title for r in partial] == ["Wiki"]
    assert asyncio.run(s.search("Plaza", max_results=5)) == []
    assert s.queries[-1] == "Plaza"


def test_fixture_search_from_yaml(tmp_path: Path) -> None:
    p = tmp_path / "search.yaml"
    p.write_text(json.dumps({k: [r.model_dump() for r in v] for k, v in FIXTURES.items()}))
    assert asyncio.run(FixtureSearch.from_yaml(p).search("Hotel Edison", max_results=1))


def test_search_tool_output_is_untrusted() -> None:
    registry = ToolRegistry([search_tool(FixtureSearch(FIXTURES))], untrusted_max_chars=10_000)
    call = BetaToolUseBlock(
        id="t1", name="web_search", input={"query": "Hotel Edison official site"}, type="tool_use"
    )
    ctx = ToolContext(agent_run_id=uuid.uuid4(), hotel_id=None, task_id=None)
    [result] = asyncio.run(registry.execute([call], ctx))
    content = str(result.result.get("content"))
    assert not result.is_error
    assert "https://www.edisonhotelnyc.com/" in content
    assert "untrusted" in content.lower()


@respx.mock(assert_all_called=False)
def test_nominatim_street_level_hit_is_no_match(
    respx_mock: respx.MockRouter, db: Connection, tmp_path: Path
) -> None:
    """No building in OSM: Nominatim returns a point on the street, which proves nothing."""
    street = [
        {
            "lat": "40.8021613",
            "lon": "-73.9453686",
            "display_name": "5th Avenue, Manhattan",
            "category": "highway",
        }
    ]
    respx_mock.get(url__startswith="https://nominatim.openstreetmap.org/search").respond(
        200, json=street, headers=JSON
    )
    nom = asyncio.run(Nominatim(make_fetcher(db, tmp_path)).geocode("768 Fifth Avenue"))
    assert isinstance(nom, GeocodeMiss) and nom.reason == "no_match"
