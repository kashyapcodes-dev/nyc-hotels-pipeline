"""Spec 16 against a committing throwaway database: compute, EWR text-only, staleness,
no partial writes, engines down, the end-of-run step, CLI, view and grants, engine clients.
Engines are replayed from tests/fixtures/routing; nothing touches the network."""

from __future__ import annotations

import asyncio
import json
import math
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from airports_fakes import (
    FEEDS,
    FIXTURES,
    POINTS,
    ReplayCar,
    ReplayTransit,
    move_geo,
    replay_engines,
    write_feeds,
)
from airports_world import NOW, SOURCES
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError
from typer.testing import CliRunner

from nychotels.cli import app
from nychotels.cli import common as cli_mod
from nychotels.domain.models import AccessMode, Airport
from nychotels.domain.routing import EWR_TRANSIT_TEXT, AccessRow
from nychotels.domain.scope import Scope
from nychotels.pipeline import airports
from nychotels.pipeline import session as session_mod
from nychotels.pipeline.passes import AirportsPass
from nychotels.pipeline.run_report import RunState
from nychotels.pipeline.worker import default_runners
from nychotels.routing.models import EngineDown, RoutingError
from nychotels.routing.osrm import OsrmClient
from nychotels.routing.otp import OtpClient
from nychotels.settings import load_routing, load_settings
from nychotels.store.airport_repo import AirportAccessRepo, HotelPoint

CFG = load_routing()
runner = CliRunner()


@pytest.fixture
def engine(airports_db: Engine) -> Engine:
    return airports_db


def table(engine: Engine, slug: str) -> dict[tuple[str, str], tuple[Any, ...]]:
    with engine.connect() as c:
        rows = c.execute(
            text(
                "SELECT a.airport::text, a.mode::text, a.minutes, a.transfers, a.route_summary"
                " FROM core.hotel_airport_access a JOIN core.hotels h ON h.id = a.hotel_id"
                " WHERE h.slug = :s ORDER BY 1, 2"
            ),
            {"s": slug},
        ).all()
    return {(r[0], r[1]): tuple(r[2:]) for r in rows}


def run(
    engine: Engine, feeds_dir: Path, **kw: Any
) -> tuple[airports.ComputeReport, ReplayTransit, ReplayCar]:
    engines, t, c = replay_engines()
    return airports.compute(engine, engines, CFG, feeds_dir=feeds_dir, now=NOW, **kw), t, c


# --------------------------------------------------------------------------- compute
def test_compute_stores_every_row_with_rounding_and_summaries(
    engine: Engine, feeds_dir: Path
) -> None:
    report, _, _ = run(engine, feeds_dir)
    assert not report.errors
    assert table(engine, "harbor-hotel") == {
        ("ewr", "car"): (33, None, None),
        ("ewr", "transit"): (None, None, EWR_TRANSIT_TEXT),
        ("jfk", "car"): (30, None, None),
        ("jfk", "transit"): (47, 1, "AirTrain \u2192 Babylon Branch"),
        ("lga", "car"): (17, None, None),
        ("lga", "transit"): (47, 1, "Q70-SBS \u2192 Ronkonkoma Branch"),
    }
    assert table(engine, "lantern-hotel") == {  # LGA transit has an empty plan: no row
        ("ewr", "car"): (32, None, None),
        ("ewr", "transit"): (None, None, EWR_TRANSIT_TEXT),
        ("jfk", "car"): (30, None, None),
        ("jfk", "transit"): (61, 1, "AirTrain \u2192 E"),
        ("lga", "car"): (17, None, None),
    }
    by = {h.slug: h for h in report.hotels}
    assert (by["harbor-hotel"].rows, by["harbor-hotel"].no_route) == (6, 0)
    assert (by["lantern-hotel"].rows, by["lantern-hotel"].no_route) == (5, 1)
    assert (report.rows, report.no_route) == (11, 1)
    for slug, point in (
        ("harbor-hotel", "harbor"),
        ("lantern-hotel", "lantern"),
    ):  # car: ceil(s / 60)
        for airport in ("jfk", "lga", "ewr"):
            raw = json.loads((FIXTURES / f"osrm_{airport}_{point}.json").read_text())
            assert table(engine, slug)[(airport, "car")][0] == math.ceil(
                raw["routes"][0]["duration"] / 60
            )


def test_rows_record_geo_method_feeds_and_departure(
    engine: Engine, feeds_dir: Path, world: dict[str, Any]
) -> None:
    run(engine, feeds_dir)
    with engine.connect() as c:
        rows = AirportAccessRepo(c).rows(world["ids"]["harbor"])
    assert len(rows) == 6
    for r in rows:
        assert (r.geo_lat, r.geo_lng) == POINTS["harbor"]
        assert r.method_version == airports.METHOD_VERSION
        assert r.feed_versions == FEEDS
        assert r.reference_departure == datetime(2026, 12, 3, 15, 0, tzinfo=UTC)  # 10:00 EST
        assert r.computed_at == NOW


def test_ewr_transit_makes_no_otp_call_but_ewr_car_is_computed(
    engine: Engine, feeds_dir: Path
) -> None:
    _, transit, car = run(engine, feeds_dir)
    assert {a for a, _ in transit.calls} == {"jfk", "lga"}  # never ewr
    assert len(transit.calls) == 4  # two hotels x jfk, lga
    assert {a for a, _ in car.calls} == {"jfk", "lga", "ewr"} and len(car.calls) == 6


def test_database_check_for_the_ewr_text_only_row(engine: Engine, world: dict[str, Any]) -> None:
    hid = world["ids"]["harbor"]
    ins = (
        "INSERT INTO core.hotel_airport_access (hotel_id, airport, mode, minutes, route_summary,"
        " geo_lat, geo_lng, computed_at, method_version, feed_versions, reference_departure)"
        " VALUES (:h, :a, :m, :min, 'x', 40.75, -73.99, now(), 'v', '{}', now())"
    )

    def attempt(a: str, m: str, minutes: int | None) -> None:
        with engine.connect() as c, c.begin():
            c.execute(text(ins), {"h": hid, "a": a, "m": m, "min": minutes})
            raise _Rollback

    class _Rollback(Exception):
        pass

    with pytest.raises(_Rollback):
        attempt("ewr", "transit", None)  # accepted
    with pytest.raises(DBAPIError, match="airport_access_minutes_rule"):
        attempt("ewr", "transit", 30)  # EWR transit with minutes
    with pytest.raises(DBAPIError, match="airport_access_minutes_rule"):
        attempt("jfk", "transit", None)  # non-EWR row without minutes
    with pytest.raises(DBAPIError, match="airport_access_minutes_rule"):
        attempt("ewr", "car", None)  # EWR car needs minutes
    with pytest.raises(_Rollback):
        attempt("ewr", "car", 40)
    with pytest.raises(DBAPIError):
        attempt("jfk", "car", 0)  # minutes must be positive


# --------------------------------------------------------------------------- staleness
def _row(**kw: Any) -> AccessRow:
    base: dict[str, Any] = {
        "airport": Airport.JFK, "mode": AccessMode.CAR, "minutes": 30, "transfers": None,
        "route_summary": None, "geo_lat": 40.75, "geo_lng": -73.99, "computed_at": NOW,
        "method_version": "airports-2", "feed_versions": {"a": 1}, "reference_departure": NOW,
    }  # fmt: skip
    return AccessRow(**{**base, **kw})


HOTEL = HotelPoint(id=uuid.uuid4(), slug="h", lat=40.75, lng=-73.99)


def test_staleness_cases() -> None:
    fresh = [_row()]
    assert not airports.stale(HOTEL, fresh, {"a": 1}, "airports-2")  # all equal
    assert airports.stale(HOTEL, [], {"a": 1}, "airports-2")  # no rows
    assert airports.stale(HOTEL, fresh, {"a": 1}, "airports-3")  # method_version differs
    assert airports.stale(HOTEL, fresh, {"a": 2}, "airports-2")  # feed_versions differ
    moved = HotelPoint(id=HOTEL.id, slug="h", lat=40.7501, lng=-73.99)
    assert airports.stale(moved, fresh, {"a": 1}, "airports-2")  # geo changed
    assert airports.stale(HOTEL, [_row(), _row(method_version="old")], {"a": 1}, "airports-2")
    assert not airports.stale(HOTEL, fresh, None, "airports-2")  # no build yet: feeds not compared


def test_stale_flag_recomputes_only_stale_hotels(
    engine: Engine, feeds_dir: Path, world: dict[str, Any]
) -> None:
    run(engine, feeds_dir)
    again, t, _ = run(engine, feeds_dir, only_stale=True)
    assert again.hotels == [] and t.calls == []  # nothing is stale
    with engine.begin() as c:  # one hotel's stored method differs
        c.execute(
            text(
                "UPDATE core.hotel_airport_access SET method_version = 'airports-0' WHERE hotel_id = :h"
            ),
            {"h": world["ids"]["lantern"]},
        )
    again, t, _ = run(engine, feeds_dir, only_stale=True)
    assert [h.slug for h in again.hotels] == ["lantern-hotel"]
    assert {d for _, d in t.calls} == {POINTS["lantern"]}
    assert airports.stale_count(engine, feeds_dir) == 0
    write_feeds(feeds_dir, {**FEEDS, "reference_date": "2026-12-08"})  # feeds changed: all stale
    assert airports.stale_count(engine, feeds_dir) == 2


def test_hotel_flag_for_unpublished_or_unknown_hotel_exits_non_zero(
    engine: Engine, feeds_dir: Path, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    with engine.begin() as c:
        c.execute(
            text(
                "INSERT INTO core.hotels (slug, dedupe_key, name, status) VALUES ('draft-hotel', 'draft', 'Draft', 'enriching')"
            )
        )
        # published with projected coordinates but no accepted geo claim
        c.execute(
            text(
                "INSERT INTO core.hotels (slug, dedupe_key, name, status, lat, lng)"
                " VALUES ('claimless-hotel', 'claimless', 'Claimless', 'published', 40.75, -73.99)"
            )
        )
    try:
        with pytest.raises(LookupError, match="status is enriching"):
            run(engine, feeds_dir, slug="draft-hotel")
        with pytest.raises(LookupError, match="no accepted geo claim"):
            run(engine, feeds_dir, slug="claimless-hotel")
        with pytest.raises(LookupError, match="no such hotel"):
            run(engine, feeds_dir, slug="nope")
        monkeypatch.setenv("DATABASE_URL", world["url"])
        monkeypatch.setattr(airports, "ROUTING_DIR", feeds_dir)
        monkeypatch.setattr(airports, "default_engines", lambda *_: replay_engines()[0])
        out = runner.invoke(app, ["airports", "compute", "--hotel", "draft-hotel"])
        assert out.exit_code == 1 and "not published with accepted geo" in out.output
        out = runner.invoke(app, ["airports", "compute", "--hotel", "claimless-hotel"])
        assert out.exit_code == 1 and "no accepted geo claim" in out.output
        ok = runner.invoke(app, ["airports", "compute", "--hotel", "harbor-hotel"])
        assert ok.exit_code == 0, ok.output
        assert "harbor-hotel" in ok.output and "rows 6" in ok.output and "lantern" not in ok.output
        assert set(table(engine, "harbor-hotel")) and table(engine, "lantern-hotel") == {}
    finally:
        with engine.begin() as c:
            c.execute(
                text("DELETE FROM core.hotels WHERE slug IN ('draft-hotel', 'claimless-hotel')")
            )


def test_geo_change_through_the_gate_makes_only_that_hotel_stale(
    engine: Engine, feeds_dir: Path, world: dict[str, Any]
) -> None:
    run(engine, feeds_dir)
    move_geo(engine, world["tmp"], world["ids"]["lantern"], POINTS["moved"], SOURCES)
    try:
        assert airports.stale_count(engine, feeds_dir) == 1
        report, _, _ = run(engine, feeds_dir, only_stale=True)
        assert [h.slug for h in report.hotels] == ["lantern-hotel"]
        assert table(engine, "lantern-hotel")[("jfk", "transit")] == (
            57,
            1,
            "AirTrain → Hempstead Branch",
        )
        assert table(engine, "lantern-hotel")[("lga", "transit")] == (58, 2, "Q72 → 7 → F")
    finally:
        move_geo(engine, world["tmp"], world["ids"]["lantern"], POINTS["lantern"], SOURCES)


# --------------------------------------------------------------------------- failure modes
@pytest.mark.parametrize("which", ["otp", "osrm"])
def test_engines_down_exit_non_zero_with_the_message_and_write_nothing(
    which: str,
    engine: Engine,
    feeds_dir: Path,
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    down = replay_engines(otp_down=which == "otp", osrm_down=which == "osrm")[0]
    with pytest.raises(airports.EnginesNotUp) as e:
        airports.compute(engine, down, CFG, feeds_dir=feeds_dir)
    assert str(e.value) == "routing engines not up: run make routing-build && make routing-up"
    assert e.value.which == which
    monkeypatch.setenv("DATABASE_URL", world["url"])
    monkeypatch.setattr(airports, "ROUTING_DIR", feeds_dir)
    monkeypatch.setattr(airports, "default_engines", lambda *_: down)
    out = runner.invoke(app, ["airports", "compute"])
    assert out.exit_code == 1
    assert "routing engines not up: run make routing-build && make routing-up" in out.output
    assert table(engine, "harbor-hotel") == {} and table(engine, "lantern-hotel") == {}


def test_an_error_on_a_later_call_keeps_the_previous_rows(engine: Engine, feeds_dir: Path) -> None:
    run(engine, feeds_dir)
    before = table(engine, "harbor-hotel")
    engines, _, car = replay_engines()
    car.fail_at = 2  # the hotel's second car call
    report = airports.compute(
        engine, engines, CFG, slug="harbor-hotel", feeds_dir=feeds_dir, now=NOW
    )
    assert (
        report.errors == 1 and report.hotels[0].error == "osrm boom" and report.hotels[0].rows == 0
    )
    assert table(engine, "harbor-hotel") == before  # no partial write, nothing replaced


def test_one_failing_hotel_does_not_stop_the_others_and_exit_is_non_zero(
    engine: Engine, feeds_dir: Path, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    engines, transit, _ = replay_engines()
    transit.fail_at = 1  # harbor's first call (slug order)
    report = airports.compute(engine, engines, CFG, feeds_dir=feeds_dir, now=NOW)
    assert [(h.slug, bool(h.error)) for h in report.hotels] == [
        ("harbor-hotel", True),
        ("lantern-hotel", False),
    ]
    assert table(engine, "harbor-hotel") == {} and len(table(engine, "lantern-hotel")) == 5
    monkeypatch.setenv("DATABASE_URL", world["url"])
    monkeypatch.setattr(airports, "ROUTING_DIR", feeds_dir)
    bad, t, _ = replay_engines()
    t.fail_at = 1
    monkeypatch.setattr(airports, "default_engines", lambda *_: bad)
    assert runner.invoke(app, ["airports", "compute"]).exit_code == 1


def test_compute_without_a_graph_build_says_so(engine: Engine, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="make routing-build"):
        airports.compute(engine, replay_engines()[0], CFG, feeds_dir=tmp_path)


# --------------------------------------------------------------------------- the airports pass
class Host:
    """The part of the orchestrator the airports pass reads."""

    def __init__(self, engine: Engine, routing: airports.Routing | None) -> None:
        self.engine, self.routing = engine, routing


def run_pass(
    engine: Engine, engines: airports.Engines, feeds_dir: Path, slugs: set[str] | None = None
) -> RunState:
    host: Any = Host(engine, airports.Routing(engines, CFG, feeds_dir))
    scope = Scope(hotel="not-used-by-this-pass", slugs=None if slugs is None else frozenset(slugs))
    state = RunState(run_id=uuid.uuid4(), scope=scope)
    step = AirportsPass()
    driver: Any = None
    for hotel in step.due(host, state):
        asyncio.run(step.run_hotel(host, hotel, state, driver))
    return state


def test_pass_computes_every_stale_hotel_when_engines_are_up(
    engine: Engine, feeds_dir: Path
) -> None:
    report = run_pass(engine, replay_engines()[0], feeds_dir).report
    assert report.airports_note is None and sum(h.rows for h in report.airports) == 11
    assert len(table(engine, "harbor-hotel")) == 6
    assert run_pass(engine, replay_engines()[0], feeds_dir).report.airports == []  # only stale


def test_pass_scoped_to_published_slugs_leaves_the_others(engine: Engine, feeds_dir: Path) -> None:
    report = run_pass(engine, replay_engines()[0], feeds_dir, {"harbor-hotel"}).report
    assert [h.slug for h in report.airports] == ["harbor-hotel"]
    assert table(engine, "lantern-hotel") == {}


def test_pass_with_engines_down_notes_the_count_and_writes_nothing(
    engine: Engine, feeds_dir: Path
) -> None:
    report = run_pass(engine, replay_engines(osrm_down=True)[0], feeds_dir).report
    assert report.airports_note == "2 published hotels need `hotels airports compute`"
    assert report.airports == [] and table(engine, "harbor-hotel") == {}


def test_pass_never_raises_even_for_a_hotel_error_or_a_broken_engine(
    engine: Engine, feeds_dir: Path
) -> None:
    engines, transit, _ = replay_engines()
    transit.fail_at = 1
    report = run_pass(engine, engines, feeds_dir).report
    assert sum(1 for h in report.airports if h.error) == 1  # reported, not raised

    class Boom:
        def ping(self) -> None:
            raise ValueError("unexpected")

    broken = airports.Engines(transit=Boom(), car=Boom())  # pyright: ignore[reportArgumentType]
    report = run_pass(engine, broken, feeds_dir).report
    assert report.airports_note == "airports step skipped: ValueError"


def test_hotels_run_prints_the_pass_and_keeps_its_exit_code(
    engine: Engine, feeds_dir: Path, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def wire(engines: airports.Engines) -> None:
        wired = airports.Routing(engines, CFG, feeds_dir)
        monkeypatch.setattr(session_mod, "routing", lambda _settings: wired)

    monkeypatch.setattr(cli_mod, "init_tracing", lambda *_a, **_k: None)  # keep the span exporter
    monkeypatch.setattr(cli_mod, "shutdown_tracing", lambda: None)
    monkeypatch.setattr(cli_mod, "init_logging", lambda *_a, **_k: None)
    monkeypatch.setenv("DATABASE_URL", world["url"])
    wire(replay_engines(otp_down=True)[0])
    out = runner.invoke(app, ["run", "--places-only"])
    assert out.exit_code == 0, out.output
    assert "2 published hotels need `hotels airports compute`" in out.output
    assert table(engine, "harbor-hotel") == {}
    wire(replay_engines()[0])
    out = runner.invoke(app, ["run", "--places-only"])
    assert out.exit_code == 0, out.output
    assert "airports: 2 hotel(s)  rows 11  no route 1  errors 0" in out.output
    bad, t, _ = replay_engines()
    t.fail_at = 1
    wire(bad)
    with engine.begin() as c:
        c.execute(text("DELETE FROM core.hotel_airport_access"))
    out = runner.invoke(app, ["run", "--places-only"])
    assert out.exit_code == 0, out.output  # a per-hotel error never fails the run
    assert "failed: otp boom" in out.output


@pytest.mark.parametrize("broken", [False, True])
def test_free_steps_after_a_review_touch_only_the_published_slugs(
    engine: Engine,
    feeds_dir: Path,
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    broken: bool,
) -> None:
    """The real wiring behind a review publish; a bad routing config only skips airports."""

    def wire(_settings: Any) -> airports.Routing:
        if broken:
            raise ValueError("bad routing.yaml")
        return airports.Routing(replay_engines()[0], CFG, feeds_dir)

    monkeypatch.setattr(session_mod, "routing", wire)
    out = asyncio.run(
        session_mod.run_free_steps(load_settings(), engine, ["harbor-hotel"], default_runners())
    )
    assert table(engine, "lantern-hotel") == {}
    if broken:
        assert out.airports_note == "airports step skipped: ValueError"
    else:
        assert [h.slug for h in out.airports] == ["harbor-hotel"]
        assert len(table(engine, "harbor-hotel")) == 6


def test_the_step_never_touches_status_claims_or_tasks(engine: Engine, feeds_dir: Path) -> None:
    def snap() -> list[Any]:
        with engine.connect() as c:
            return [
                c.execute(text(q)).all()
                for q in (
                    "SELECT slug, status::text, confidence, lat, lng, published_at FROM core.hotels ORDER BY slug",
                    "SELECT id, status::text, confidence FROM evidence.claims ORDER BY id",
                    "SELECT count(*) FROM pipeline.tasks",
                    "SELECT count(*) FROM pipeline.agent_runs",
                    "SELECT count(*) FROM audit.claim_events",
                )
            ]

    before = snap()
    run(engine, feeds_dir)
    assert snap() == before


# --------------------------------------------------------------------------- view and grants
def test_view_is_published_only_and_app_web_cannot_read_the_table(
    engine: Engine, feeds_dir: Path, world: dict[str, Any]
) -> None:
    run(engine, feeds_dir)
    with engine.begin() as c:
        c.execute(
            text("UPDATE core.hotels SET status = 'needs_review' WHERE slug = 'lantern-hotel'")
        )
    try:
        with engine.connect() as c, c.begin():
            c.execute(text("SET LOCAL ROLE app_web"))
            got = (
                c.execute(text("SELECT DISTINCT hotel_id FROM content.v_hotel_airport_access"))
                .scalars()
                .all()
            )
            assert got == [world["ids"]["harbor"]]  # the unpublished hotel's rows are hidden
            cols = list(
                c.execute(text("SELECT * FROM content.v_hotel_airport_access LIMIT 1")).keys()
            )
        assert cols == [
            "hotel_id", "airport", "mode", "minutes", "transfers", "route_summary", "computed_at",
            "method_version", "feed_versions", "reference_departure", "geo_lat", "geo_lng",
        ]  # fmt: skip
        assert not [c for c in cols if "excerpt" in c or "snapshot" in c]
        with engine.connect() as c, c.begin():
            c.execute(text("SET LOCAL ROLE app_web"))
            with pytest.raises(DBAPIError, match="permission denied"):
                c.execute(text("SELECT * FROM core.hotel_airport_access"))
        with engine.connect() as c, c.begin():
            c.execute(text("SET LOCAL ROLE app_pipeline"))
            n = c.execute(text("SELECT count(*) FROM core.hotel_airport_access")).scalar_one()
            assert n == 11
    finally:
        with engine.begin() as c:
            c.execute(
                text("UPDATE core.hotels SET status = 'published' WHERE slug = 'lantern-hotel'")
            )


def test_only_pipeline_code_writes_the_table() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "nychotels"
    writers = {
        p.relative_to(root).as_posix()
        for p in root.rglob("*.py")
        if p.name != "models.py"
        and "hotel_airport_access" in p.read_text()
        and ("INSERT" in p.read_text() or "DELETE" in p.read_text())
    }
    assert writers == {"store/airport_repo.py"}
    gate_src = (root / "pipeline" / "gate.py").read_text() + (
        root / "store" / "publication.py"
    ).read_text()
    assert "hotel_airport_access" not in gate_src and "HotelAirportAccess" not in gate_src


# --------------------------------------------------------------------------- engine clients
def test_otp_client_posts_a_graphql_plan_and_parses_the_answer() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.method == "GET":
            return httpx.Response(200, json={"serverInfo": {}})
        return httpx.Response(
            200,
            json=json.loads(
                (
                    Path(__file__).parent / "fixtures/routing/authored_otp_two_itineraries.json"
                ).read_text()
            ),
        )

    client = OtpClient(
        "http://127.0.0.1:8080",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_walk_m=1500,
    )
    client.ping()
    depart = datetime(2026, 12, 3, 10, 0)
    got = client.plan((40.6439, -73.7826), (40.75, -73.99), depart)
    assert got is not None and got.minutes == 63  # the authored 3721 s itinerary
    post = seen[-1]
    assert post.url.path == "/otp/gtfs/v1"
    sent = json.loads(post.content)
    assert sent["variables"]["from"] == {"lat": 40.6439, "lon": -73.7826}
    assert (sent["variables"]["date"], sent["variables"]["time"]) == ("2026-12-03", "10:00")
    assert sent["variables"]["walk"] == 1500.0 and "arriveBy: false" in sent["query"]


def test_osrm_client_uses_lng_lat_order_and_maps_no_route_and_down() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if "-73.99,40.75" in req.url.path and "NOROUTE" in req.url.path:
            return httpx.Response(400, json={"code": "NoRoute"})
        return httpx.Response(200, json={"code": "Ok", "routes": [{"duration": 1500}]})

    client = OsrmClient(
        "http://127.0.0.1:5000", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    got = client.route((40.7740, -73.8720), (40.75, -73.99))
    assert got is not None and got.minutes == 25
    assert seen[-1].url.path == "/route/v1/driving/-73.872,40.774;-73.99,40.75"
    assert dict(seen[-1].url.params) == {
        "alternatives": "false",
        "overview": "false",
        "steps": "false",
    }

    def down(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    dead = OsrmClient(
        "http://127.0.0.1:5000", client=httpx.Client(transport=httpx.MockTransport(down))
    )
    with pytest.raises(EngineDown):
        dead.ping()
    with pytest.raises(RoutingError):
        dead.route((40.7, -73.8), (40.8, -73.9))
    dead_otp = OtpClient(
        "http://127.0.0.1:8080", client=httpx.Client(transport=httpx.MockTransport(down))
    )
    with pytest.raises(EngineDown):
        dead_otp.ping()
    assert load_settings(environ={}).routing.timeout_s > 0
