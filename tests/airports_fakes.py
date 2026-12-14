"""Spec 16 test doubles: engines that replay the committed responses under tests/fixtures/routing
(keyed by airport, mode and the hotel point), a counting fake, and a helper that moves a hotel's
accepted geo through the real recorder and gate."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import JsonValue
from refresh_fakes import gate_deps, start
from sqlalchemy import Engine

from nychotels.domain.models import AgentRole as Role
from nychotels.domain.models import Airport, EntityType, NewClaim
from nychotels.domain.routing import RoutingConfig
from nychotels.evidence.record import Recorder, Rejected
from nychotels.pipeline import gate
from nychotels.pipeline.airports import Engines
from nychotels.routing.models import CarResult, EngineDown, RoutingError, TransitResult
from nychotels.routing.summary import parse_osrm_route, parse_otp_plan
from nychotels.settings import SourcesConfig, load_routing, load_settings, load_sources
from nychotels.sources.snapshots import SnapshotStore

FIXTURES = Path(__file__).parent / "fixtures" / "routing"
INDEX: dict[str, Any] = json.loads((FIXTURES / "index.json").read_text())
POINTS: dict[str, tuple[float, float]] = {k: (v[0], v[1]) for k, v in INDEX["hotels"].items()}


def _airport(origin: tuple[float, float], cfg: RoutingConfig) -> str:
    for code, d in cfg.destinations.items():
        if (d.lat, d.lng) == origin:
            return code.value
    raise AssertionError(f"origin {origin} is not an airport destination")


def _load(mode: str, airport: str, dest: tuple[float, float]) -> dict[str, Any] | None:
    for r in INDEX["responses"]:
        if r["mode"] == mode and r["airport"] == airport and tuple(r["dest"]) == dest:
            body: dict[str, Any] = json.loads((FIXTURES / r["file"]).read_text())
            return body
    return None


class ReplayTransit:
    def __init__(self, cfg: RoutingConfig | None = None, *, down: bool = False) -> None:
        self.cfg = cfg or load_routing()
        self.down = down
        self.calls: list[tuple[str, tuple[float, float]]] = []
        self.fail_at: int | None = None  # 1-based call number that raises

    def ping(self) -> None:
        if self.down:
            raise EngineDown("otp")

    def plan(
        self, origin: tuple[float, float], dest: tuple[float, float], depart: datetime
    ) -> TransitResult | None:
        airport = _airport(origin, self.cfg)
        self.calls.append((airport, dest))
        if self.fail_at == len(self.calls):
            raise RoutingError("otp boom")
        body = _load("transit", airport, dest)
        if body is None:
            raise RoutingError(f"no recorded otp response for {airport} {dest}")
        return parse_otp_plan(body)


class ReplayCar:
    def __init__(self, cfg: RoutingConfig | None = None, *, down: bool = False) -> None:
        self.cfg = cfg or load_routing()
        self.down = down
        self.calls: list[tuple[str, tuple[float, float]]] = []
        self.fail_at: int | None = None

    def ping(self) -> None:
        if self.down:
            raise EngineDown("osrm")

    def route(self, origin: tuple[float, float], dest: tuple[float, float]) -> CarResult | None:
        airport = _airport(origin, self.cfg)
        self.calls.append((airport, dest))
        if self.fail_at == len(self.calls):
            raise RoutingError("osrm boom")
        body = _load("car", airport, dest)
        if body is None:
            raise RoutingError(f"no recorded osrm response for {airport} {dest}")
        return parse_osrm_route(body)


def replay_engines(
    *, otp_down: bool = False, osrm_down: bool = False
) -> tuple[Engines, ReplayTransit, ReplayCar]:
    t, c = ReplayTransit(down=otp_down), ReplayCar(down=osrm_down)
    return Engines(transit=t, car=c), t, c


FEEDS: dict[str, Any] = {
    "feeds": {
        "subway": {"version": "20261028", "start": "2026-11-01", "end": "2027-05-15"},
        "airtrain_jfk": {
            "version": "airtrain-jfk-2026-12-02",
            "start": "2026-01-01",
            "end": "2027-12-31",
        },
    },
    "osm": {"extracts": [{"last_modified": "Tue, 01 Dec 2026 21:00:00 GMT"}]},
    "images": {"otp": "opentripplanner:2.10.0", "osrm": "osrm-backend:v6.0.0"},
    "reference_date": "2026-12-03",
}


def write_feeds(directory: Path, data: dict[str, Any] | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "feeds.json").write_text(json.dumps(data or FEEDS))
    return directory


def move_geo(
    engine: Engine,
    tmp_path: Path,
    hotel_id: uuid.UUID,
    point: tuple[float, float],
    sources: SourcesConfig | None = None,
) -> None:
    """The accepted geo changes: the old claim is retired, a new two-source system claim is
    recorded and the gate projects it (only the gate writes hotels.lat/lng)."""
    sources = sources or load_sources()
    text_ = f"moved point {point[0]}, {point[1]} (GeoSearch)"
    value: dict[str, JsonValue] = {"lat": point[0], "lng": point[1]}
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE evidence.claims SET status = 'superseded'"
            f" WHERE attribute = 'geo' AND entity_id = '{hotel_id}'"
        )
        store = SnapshotStore(conn, sources, base_dir=tmp_path)
        rec = Recorder.from_session(conn, store.text, load_settings())
        a = store.put(
            f"https://geosearch.planninglabs.nyc/v2/search?{uuid.uuid4().hex}",
            text_,
            "html",
            robots_allowed=True,
        ).id
        b = store.put(
            f"https://nominatim.openstreetmap.org/search?{uuid.uuid4().hex}",
            text_,
            "html",
            robots_allowed=True,
        ).id
        run = start(conn, Role.SYSTEM, hotel_id)
        out = rec.record_claim(
            NewClaim(
                hotel_id=hotel_id,
                entity_type=EntityType.HOTEL,
                entity_id=hotel_id,
                attribute="geo",
                value=value,
                snapshot_id=a,
                evidence_excerpt=text_,
                agent_run_id=run,
            )
        )
        assert not isinstance(out, Rejected), out
        rec.record_check(out.id, run, value, text_, b, "agrees")
    result = gate.evaluate(hotel_id, gate_deps(engine, sources))
    assert result.decision.value == "published", result


EXPECTED_AIRPORTS = [a.value for a in Airport]
