"""Spec 16 pure units: OTP and OSRM parsing, route summaries, loopback guard, reference date,
feed guard, hand-authored AirTrain GTFS. No database, no network."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from nychotels.domain.models import Airport
from nychotels.domain.routing import is_loopback_url
from nychotels.routing import feeds
from nychotels.routing.models import RoutingError
from nychotels.routing.summary import parse_osrm_route, parse_otp_plan, route_summary
from nychotels.settings import RoutingSettings, load_routing, load_settings

FIX = Path(__file__).parent / "fixtures" / "routing"
ROOT = Path(__file__).resolve().parents[1]


def fx(name: str) -> dict[str, Any]:
    body: dict[str, Any] = json.loads((FIX / f"{name}.json").read_text())
    return body


def leg(mode: str, short: str | None = None, agency: str = "MTA") -> dict[str, Any]:
    route = {"shortName": short, "longName": short, "agency": {"name": agency}} if short else None
    return {"mode": mode, "route": route}


# --------------------------------------------------------------------------- OTP
def test_fastest_itinerary_by_duration_is_chosen() -> None:
    got = parse_otp_plan(fx("authored_otp_two_itineraries"))  # 4800 s via A, 3721 s via E
    assert got is not None
    assert (got.minutes, got.transfers, got.route_summary) == (63, 1, "AirTrain → E")


def test_minutes_round_up_never_down() -> None:
    body = {"data": {"plan": {"itineraries": [{"duration": 3601, "legs": [leg("SUBWAY", "7")]}]}}}
    got = parse_otp_plan(body)
    assert got is not None and got.minutes == 61
    body["data"]["plan"]["itineraries"][0]["duration"] = 3600
    again = parse_otp_plan(body)
    assert again is not None and again.minutes == 60


def test_transfers_are_transit_legs_minus_one() -> None:
    one = {
        "data": {
            "plan": {
                "itineraries": [
                    {"duration": 600, "legs": [leg("WALK"), leg("BUS", "M60"), leg("WALK")]}
                ]
            }
        }
    }
    two = {"data": {"plan": {"itineraries": [{"duration": 600, "legs": [leg("BUS", "Q70"), leg("SUBWAY", "7"), leg("SUBWAY", "7"), leg("RAIL", "Babylon")]}]}}}  # fmt: skip
    r1, r2 = parse_otp_plan(one), parse_otp_plan(two)
    assert r1 is not None and r2 is not None
    assert (r1.transfers, r2.transfers) == (0, 3)


def test_walk_only_plan_yields_no_row() -> None:
    assert parse_otp_plan(fx("otp_walk_only")) is None


def test_empty_plan_is_no_route() -> None:
    assert parse_otp_plan(fx("otp_lga_lantern")) is None
    assert parse_otp_plan({"data": {"plan": None}}) is None


def test_walk_only_is_skipped_for_a_slower_transit_itinerary() -> None:
    body = {"data": {"plan": {"itineraries": [
        {"duration": 100, "legs": [leg("WALK")]},
        {"duration": 2000, "legs": [leg("SUBWAY", "F")]},
    ]}}}  # fmt: skip
    got = parse_otp_plan(body)
    assert got is not None and got.route_summary == "F"


def test_error_payload_and_malformed_body_raise() -> None:
    with pytest.raises(RoutingError):
        parse_otp_plan({"errors": [{"message": "boom"}]})
    with pytest.raises(RoutingError):
        parse_otp_plan({"data": {"plan": {"itineraries": [{"legs": [leg("BUS", "M1")]}]}}})
    with pytest.raises(RoutingError):
        parse_otp_plan({})


# --------------------------------------------------------------------------- summary text
def test_route_summary_formats() -> None:
    assert (
        route_summary([leg("RAIL", "AirTrain", "AirTrain JFK"), leg("SUBWAY", "E")])
        == "AirTrain → E"
    )
    assert route_summary([leg("BUS", "Q70"), leg("SUBWAY", "7")]) == "Q70 → 7"
    assert route_summary([leg("SUBWAY", "A")]) == "A"  # single leg


def test_route_summary_collapses_repeats_and_keeps_feed_names() -> None:
    legs = [leg("SUBWAY", "7"), leg("SUBWAY", "7"), leg("BUS", "M60-SBS"), leg("BUS", "M60-SBS")]
    assert route_summary(legs) == "7 → M60-SBS"  # SBS/express names kept as the feed has them
    assert route_summary([leg("BUS", "X27"), leg("SUBWAY", "7")]) == "X27 → 7"


def test_airtrain_is_named_by_agency_too() -> None:
    assert route_summary([leg("RAIL", "Jamaica", "AirTrain JFK (Port Authority)")]) == "AirTrain"


def test_walk_legs_are_not_in_the_summary() -> None:
    got = parse_otp_plan(fx("authored_otp_q70_7"))
    assert got is not None and got.route_summary == "Q70 → 7"
    assert "walk" not in got.route_summary.lower()


# --------------------------------------------------------------------------- OSRM
def test_osrm_minutes_are_ceil_of_seconds() -> None:
    for sec, minutes in ((1500, 25), (1501, 26), (1201, 21), (59, 1)):
        got = parse_osrm_route({"code": "Ok", "routes": [{"duration": sec}]})
        assert got is not None and got.minutes == minutes


def test_osrm_no_route_is_none_and_malformed_raises() -> None:
    assert parse_osrm_route(fx("osrm_no_route")) is None
    with pytest.raises(RoutingError):
        parse_osrm_route(fx("osrm_malformed"))
    with pytest.raises(RoutingError):
        parse_osrm_route({"code": "InvalidQuery"})
    with pytest.raises(RoutingError):
        parse_osrm_route({"code": "Ok", "routes": [{"duration": "soon"}]})


# --------------------------------------------------------------------------- loopback guard
@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8080", "http://localhost:5000", "http://[::1]:80"]
)
def test_loopback_urls_are_accepted(url: str) -> None:
    assert is_loopback_url(url)
    RoutingSettings(otp_base_url=url, osrm_base_url=url)


@pytest.mark.parametrize(
    "url", ["http://example.com:8080", "http://10.0.0.5:5000", "http://192.168.1.2"]
)
def test_non_loopback_base_urls_are_rejected_at_config_load(url: str) -> None:
    with pytest.raises(ValidationError, match="loopback"):
        RoutingSettings(otp_base_url=url)
    with pytest.raises(ValidationError, match="loopback"):
        RoutingSettings(osrm_base_url=url)
    with pytest.raises(ValidationError):
        load_settings(environ={"NYCHOTELS__ROUTING__OTP_BASE_URL": url})


def test_committed_config_is_loopback_and_complete() -> None:
    s = load_settings(environ={})
    assert is_loopback_url(s.routing.otp_base_url) and is_loopback_url(s.routing.osrm_base_url)
    cfg = load_routing()
    assert set(cfg.destinations) == set(Airport)
    assert all(d.source for d in cfg.destinations.values())


# --------------------------------------------------------------------------- reference date
RANGE = (date(2026, 11, 1), date(2027, 5, 15))


def test_reference_date_is_next_mon_thu_inside_every_range() -> None:
    ranges = {"subway": RANGE, "bus": (date(2026, 11, 20), date(2027, 3, 1))}
    assert feeds.reference_date(date(2026, 12, 2), ranges) == date(2026, 12, 2)  # Wednesday
    assert feeds.reference_date(date(2026, 12, 4), ranges) == date(2026, 12, 7)  # Fri -> Mon
    assert feeds.reference_date(date(2026, 12, 5), ranges) == date(2026, 12, 7)  # Sat -> Mon
    assert feeds.reference_date(date(2026, 10, 1), ranges) == date(
        2026, 11, 23
    )  # before: start (Mon)


def test_reference_date_empty_intersection_names_the_feeds() -> None:
    ranges = {"subway": RANGE, "airtrain": (date(2027, 6, 1), date(2027, 12, 31))}
    with pytest.raises(feeds.NoReferenceDate, match="subway") as e:
        feeds.reference_date(date(2026, 12, 2), ranges)
    assert "airtrain" in str(e.value) and "2027-06-01" in str(e.value)


def test_reference_date_needs_a_weekday_before_the_range_ends() -> None:
    ranges = {"x": (date(2026, 12, 4), date(2026, 12, 6))}  # Fri-Sun only
    with pytest.raises(feeds.NoReferenceDate):
        feeds.reference_date(date(2026, 12, 2), ranges)


def test_departure_is_ten_local() -> None:
    d = feeds.departure_at(date(2026, 12, 3), "10:00", "America/New_York")
    assert (d.hour, d.minute, d.utcoffset().total_seconds() / 3600) == (10, 0, -5)  # pyright: ignore[reportOptionalMemberAccess]


# --------------------------------------------------------------------------- graph guard
@pytest.mark.parametrize(
    "name", ["njtransit-gtfs.zip", "nj_transit_rail", "path-gtfs.zip", "newark_airtrain", "ewr"]
)
def test_graph_refuses_forbidden_feed_names(name: str) -> None:
    if name == "ewr":
        feeds.check_no_forbidden([name])  # an airport code alone is not an operator
        return
    with pytest.raises(feeds.ForbiddenFeed):
        feeds.check_no_forbidden(["subway-gtfs.zip", name])


def test_graph_refuses_forbidden_agencies_inside_a_feed() -> None:
    with pytest.raises(feeds.ForbiddenFeed):
        feeds.check_no_forbidden(["rail-gtfs.zip"], {"rail": ["NJ TRANSIT RAIL"]})
    with pytest.raises(feeds.ForbiddenFeed):
        feeds.check_no_forbidden(["x-gtfs.zip"], {"x": ["Port Authority Trans-Hudson"]})


AIRTRAIN = ROOT / "data/reference/airtrain_jfk"
# The AirTrain list is not distributed (DATA.md): its tests run only where it was compiled.
needs_airtrain = pytest.mark.skipif(not AIRTRAIN.is_dir(), reason="AirTrain list not compiled")


def test_graph_accepts_the_configured_feeds() -> None:
    cfg = load_routing()
    feeds.check_no_forbidden([f.name for f in cfg.feeds])
    if AIRTRAIN.is_dir():
        airtrain = feeds.read_gtfs(AIRTRAIN)
        feeds.check_no_forbidden(["airtrain_jfk"], {"airtrain_jfk": feeds.agency_names(airtrain)})


# --------------------------------------------------------------------------- AirTrain GTFS
def _table(files: dict[str, str], name: str) -> list[dict[str, str]]:
    return feeds._rows(files[name])  # pyright: ignore[reportPrivateUsage]


@needs_airtrain
def test_airtrain_gtfs_parses_and_covers_the_reference_date() -> None:
    files = feeds.read_gtfs(AIRTRAIN)
    for required in (
        "agency.txt",
        "stops.txt",
        "routes.txt",
        "trips.txt",
        "stop_times.txt",
        "calendar.txt",
        "feed_info.txt",
    ):
        assert required in files, required
    assert (ROOT / "data/reference/airtrain_jfk/README.md").read_text().count("jfkairport.com") >= 1
    start, end = feeds.calendar_range(files)
    assert start <= date(2026, 12, 3) <= end
    assert feeds.reference_date(date(2026, 12, 2), {"airtrain": (start, end)}) == date(2026, 12, 2)
    info = _table(files, "feed_info.txt")[0]
    assert "jfkairport.com" in info["feed_publisher_url"] and info["feed_version"]


@needs_airtrain
def test_airtrain_gtfs_has_no_undefined_stop_and_serves_every_terminal() -> None:
    files = feeds.read_gtfs(AIRTRAIN)
    stops = {r["stop_id"]: r["stop_name"] for r in _table(files, "stops.txt")}
    used = {r["stop_id"] for r in _table(files, "stop_times.txt")}
    assert used <= set(stops), used - set(stops)
    trips = {r["trip_id"] for r in _table(files, "trips.txt")}
    assert {r["trip_id"] for r in _table(files, "stop_times.txt")} == trips
    assert {r["trip_id"] for r in _table(files, "frequencies.txt")} <= trips
    assert {"Jamaica Station (AirTrain)", "Howard Beach (AirTrain)"} <= set(stops.values())
    assert {n for n in stops.values() if n.startswith("JFK Terminal")} == {
        "JFK Terminal 1", "JFK Terminal 4", "JFK Terminal 5",
    }  # fmt: skip
    assert all(r["route_short_name"] == "AirTrain" for r in _table(files, "routes.txt"))
