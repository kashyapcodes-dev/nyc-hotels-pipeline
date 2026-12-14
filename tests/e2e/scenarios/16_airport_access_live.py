"""Spec 16, live ($0: local engines, no model): airport access for the 20 seed hotels, in a
throwaway copy of the development database.

Needs `make routing-build && make routing-up`. If either engine is down the scenario FAILS fast
with the clear message (never skipped silently). Runs `hotels airports compute` (credentials
removed from the environment: nothing here can call a model), then asserts: every published
hotel has transit jfk/lga, the EWR text-only transit row and car x3; values are positive
integers; the rows' geo equals the hotel's ACCEPTED `geo` claim; the reference departure is a
Mon-Thu 10:00 local inside every feed's calendar range; feed_versions is populated; no claim,
status or task changed; the site renders the sections. Sanity bounds (JFK transit 30-100, LGA
car 10-45, EWR car 25-70, LGA transit 25-100, JFK car 20-80 min) flag outliers in
`var/e2e/report.md` and `var/e2e/16_airport_access_live.md`; they never fail the scenario.
"""

from __future__ import annotations

import re
import time
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from conftest import db_url_for_tests
from e2e.scenario_registry import E2E_DIR, E2ERun, scenario, web_url
from sqlalchemy import create_engine, text
from typer.testing import CliRunner

from nychotels.cli import app
from nychotels.domain.routing import EWR_TRANSIT_TEXT
from nychotels.pipeline import airports
from nychotels.routing.feeds import departure_at
from nychotels.settings import load_routing, load_settings
from nychotels.store.db import init_db, make_engine

CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
REPORT = E2E_DIR / "16_airport_access_live.md"
BOUNDS: dict[tuple[str, str], tuple[int, int]] = {
    ("jfk", "transit"): (30, 100),
    ("lga", "car"): (10, 45),
    ("ewr", "car"): (25, 70),
    ("lga", "transit"): (25, 100),
    ("jfk", "car"): (20, 80),
}
EXPECTED = {
    ("jfk", "transit"), ("lga", "transit"), ("ewr", "transit"),
    ("jfk", "car"), ("lga", "car"), ("ewr", "car"),
}  # fmt: skip


@scenario("airport_access_live", mode="live", est_cost_usd=0.0)
def test_airport_access_live(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, e2e: E2ERun) -> None:
    for key in CREDENTIAL_VARS:
        monkeypatch.delenv(key, raising=False)
    settings = load_settings()
    cfg = load_routing()
    engines = airports.default_engines(settings.routing, cfg)
    try:
        airports.check_engines(engines)
    except airports.EnginesNotUp as e:
        pytest.fail(str(e), pytrace=False)  # fail fast, never skip
    feeds = airports.current_feeds()
    assert feeds is not None, "var/routing/feeds.json missing: run make routing-build"

    dev = db_url_for_tests("")
    copy = db_url_for_tests("_airports_live_e2e")
    admin = create_engine(dev.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{copy.database}" WITH (FORCE)'))
        try:
            c.execute(text(f'CREATE DATABASE "{copy.database}" TEMPLATE "{dev.database}"'))
        except Exception as e:
            pytest.fail(  # loud, never a silent skip
                f"cannot copy {dev.database} ({type(e).__name__}): close other sessions on it",
                pytrace=False,
            )
    admin.dispose()
    url = copy.render_as_string(hide_password=False)
    engine = make_engine(url)
    init_db(engine)  # migration 012
    monkeypatch.setenv("DATABASE_URL", url)

    def snapshot() -> list[Any]:
        with engine.connect() as c:
            return [
                c.execute(text(q)).all()
                for q in (
                    "SELECT slug, status::text, confidence, lat, lng FROM core.hotels ORDER BY slug",
                    "SELECT id, status::text, confidence FROM evidence.claims ORDER BY id",
                    "SELECT count(*) FROM pipeline.tasks",
                    "SELECT count(*) FROM pipeline.agent_runs",
                )
            ]

    before = snapshot()
    with engine.connect() as c:
        published = list(
            c.execute(
                text(
                    "SELECT id, slug, lat::float, lng::float FROM core.hotels WHERE status = 'published' ORDER BY slug"
                )
            ).all()
        )
    if not published:
        pytest.fail(
            "no published hotels in the development database: nothing to compute", pytrace=False
        )

    started = time.monotonic()
    ran = CliRunner().invoke(app, ["airports", "compute"])
    elapsed = time.monotonic() - started
    assert ran.exit_code == 0, ran.output
    summary = re.search(r"no route (\d+)  errors (\d+)", ran.output)
    assert summary is not None, ran.output
    no_route_cases, errors = int(summary[1]), int(summary[2])
    assert errors == 0

    with engine.connect() as c:
        rows = c.execute(
            text(
                "SELECT h.slug, a.airport::text AS airport, a.mode::text AS mode, a.minutes,"
                " a.transfers, a.route_summary, a.geo_lat::float AS lat, a.geo_lng::float AS lng,"
                " a.reference_departure, a.feed_versions, a.method_version"
                " FROM core.hotel_airport_access a JOIN core.hotels h ON h.id = a.hotel_id"
                " ORDER BY h.slug, a.airport, a.mode"
            )
        ).all()
        accepted = {
            r.slug: r
            for r in c.execute(  # the latest accepted geo claim per hotel
                text(
                    "SELECT DISTINCT ON (h.slug) h.slug, (cl.value->>'lat')::float AS lat,"
                    " (cl.value->>'lng')::float AS lng"
                    " FROM evidence.claims cl JOIN core.hotels h ON h.id = cl.entity_id"
                    " WHERE cl.entity_type = 'hotel' AND cl.attribute = 'geo' AND cl.status = 'accepted'"
                    " ORDER BY h.slug, cl.updated_at DESC, cl.id"
                )
            )
        }
    by_hotel: dict[str, dict[tuple[str, str], Any]] = {}
    for r in rows:
        by_hotel.setdefault(r.slug, {})[(r.airport, r.mode)] = r
    for _hid, slug, lat, lng in published:
        got = by_hotel.get(slug, {})
        missing = EXPECTED - set(got)
        assert not missing, (slug, sorted(missing))  # a no-route case fails: owner reviews it
        assert (
            got[("ewr", "transit")].route_summary == EWR_TRANSIT_TEXT
            and got[("ewr", "transit")].minutes is None
        )
        for key, r in got.items():
            if key != ("ewr", "transit"):
                assert isinstance(r.minutes, int) and r.minutes > 0, (slug, key)
            assert (r.lat, r.lng) == pytest.approx((lat, lng), abs=1e-6)
            assert slug in accepted and (accepted[slug].lat, accepted[slug].lng) == pytest.approx(
                (lat, lng), abs=1e-6
            )
            assert (
                r.feed_versions
                and r.feed_versions == feeds
                and r.method_version == airports.METHOD_VERSION
            )
            local = r.reference_departure.astimezone(
                departure_at(date(2026, 1, 1), "10:00", cfg.timezone).tzinfo
            )
            assert (local.hour, local.minute) == (10, 0) and local.weekday() <= 3, (slug, local)
            day = local.date().isoformat()
            for name, f in feeds["feeds"].items():
                assert f["start"] <= day <= f["end"], (slug, name, day)
    assert snapshot() == before  # no status, claim, task or run changed

    web_url_ = web_url(url, "SELECT 1 FROM content.v_hotel_airport_access LIMIT 1")
    monkeypatch.setenv("DATABASE_URL_WEB", web_url_)
    site_dir = tmp_path / "dist"
    built = CliRunner().invoke(app, ["site", "build", "--out", str(site_dir)])
    assert built.exit_code == 0, built.output
    for _hid, slug, _lat, _lng in published:  # only published hotels have pages
        page = (site_dir / "hotels" / slug / "index.html").read_text(encoding="utf-8")
        assert "Getting here" in page and "(est.)" in page and EWR_TRANSIT_TEXT in page, slug

    # report: per airport/mode stats and outliers (flagged, never failed)
    stats: list[str] = []
    outliers: list[str] = []
    for key in sorted({(r.airport, r.mode) for r in rows}):
        vals = [r.minutes for r in rows if (r.airport, r.mode) == key and r.minutes is not None]
        if not vals:
            continue
        low, mid, high = airports.minutes_stats(vals) or (0, 0, 0)
        stats.append(f"| {key[0]} | {key[1]} | {len(vals)} | {low} | {mid} | {high} |")
        if key in BOUNDS:
            lo, hi = BOUNDS[key]
            outliers += [
                f"| {r.slug} | {r.airport} | {r.mode} | {r.minutes} | {r.route_summary or '-'} |"
                for r in rows
                if (r.airport, r.mode) == key
                and r.minutes is not None
                and not lo <= r.minutes <= hi
            ]
    ref = by_hotel[published[0].slug][("ewr", "car")].reference_departure
    block = [
        "## Spec 16 live: airport access",
        "",
        f"hotels published {len(published)}; with rows {len(by_hotel)}; rows {len(rows)}; "
        f"no-route cases {no_route_cases}; run time {elapsed:.1f} s; reference departure {ref.isoformat()}",
        "",
        "| airport | mode | n | min | median | max |",
        "|---|---|---|---|---|---|",
        *stats,
        "",
        f"Outliers outside the sanity bounds ({len(outliers)}), for owner review:",
        "",
        "| hotel | airport | mode | minutes | route |",
        "|---|---|---|---|---|",
        *(outliers or ["| none | | | | |"]),
        "",
        f"No-route cases (hotel x airport x mode, not stored): {no_route_cases}",
    ]
    e2e.sections.append("\n".join(block))
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("# Spec 16 live: airport access\n\n" + "\n".join(block[2:]) + "\n")
    e2e.counts = {
        "hotels": len(by_hotel),
        "rows": len(rows),
        "outliers": len(outliers),
        "no_route": no_route_cases,
    }
