"""Spec 15, live ($0: public open-data APIs, no model): real DOHMH, Overpass, Wikidata and NYS
data for the 20 seed hotels, in a throwaway copy of the development database.

`hotels sources refresh-places` downloads the datasets (snapshots under `var/`), then
`hotels run --places-only` works the `places` role on every published hotel (no other role, no
model; the API keys are removed from the environment) and the site is built.

Asserts: no hotel leaves `published`; every shown place has an ACCEPTED `walk_minutes` claim of
10 or less and per-kind caps hold; every restaurant with a grade shows grade A; no excerpt on
built pages. Counts per hotel and category (found, matched, shown, single_source, osm_only) go
to `var/e2e/report.md` and `var/e2e/15_local_places_live.md`.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest
from conftest import db_url_for_tests
from e2e.scenario_registry import E2E_DIR, E2ERun, scenario, web_url
from sqlalchemy import create_engine, text
from typer.testing import CliRunner

from nychotels.cli import app
from nychotels.settings import load_places
from nychotels.store.db import init_db, make_engine

CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
REPORT = E2E_DIR / "15_local_places_live.md"


def _no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """The places pass uses no model: take the keys away so no LLM work could possibly run."""
    for key in CREDENTIAL_VARS:
        monkeypatch.delenv(key, raising=False)


@scenario("local_places_live", mode="live", est_cost_usd=0.0)
def test_local_places_live(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, e2e: E2ERun) -> None:
    _no_credentials(monkeypatch)
    dev = db_url_for_tests("")
    copy = db_url_for_tests("_places_live_e2e")
    admin = create_engine(dev.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{copy.database}" WITH (FORCE)'))
        try:
            c.execute(text(f'CREATE DATABASE "{copy.database}" TEMPLATE "{dev.database}"'))
        except Exception as e:
            pytest.fail(
                f"cannot copy {dev.database}: {type(e).__name__} (close other sessions)",
                pytrace=False,
            )
    admin.dispose()
    url = copy.render_as_string(hide_password=False)
    engine = make_engine(url)
    init_db(engine)  # migrations 010/011
    monkeypatch.setenv("DATABASE_URL", url)
    with engine.connect() as c:
        before = dict(c.execute(text("SELECT slug, status::text FROM core.hotels")).all())
    published_before = {s for s, st in before.items() if st == "published"}
    if not published_before:
        pytest.fail("no published hotels in the development database", pytrace=False)
    with engine.begin() as c:  # the copy may already have run places: make every hotel due again
        c.execute(text("DELETE FROM pipeline.tasks WHERE agent_role = 'places'"))

    runner = CliRunner()
    refreshed = runner.invoke(app, ["sources", "refresh-places"])
    assert refreshed.exit_code == 0, refreshed.output
    ran = runner.invoke(app, ["run", "--places-only"])
    assert ran.exit_code == 0, ran.output
    assert "places: run hotels sources refresh-places" not in ran.output, ran.output  # not skipped
    assert "places pass:" in ran.output, ran.output

    site_dir = tmp_path / "dist"
    monkeypatch.setenv("DATABASE_URL_WEB", web_url(url))
    built = runner.invoke(app, ["site", "build", "--out", str(site_dir)])
    assert built.exit_code == 0, built.output

    cfg = load_places()
    with engine.connect() as c:
        after = dict(c.execute(text("SELECT slug, status::text FROM core.hotels")).all())
        shown = c.execute(
            text(
                "SELECT h.slug, v.kind::text AS kind, v.walk_minutes, v.inspection_grade, v.name"
                " FROM content.v_published_places v JOIN core.hotels h ON h.id = v.hotel_id"
            )
        ).all()
        accepted_walk = dict(
            c.execute(
                text(
                    "SELECT entity_id, min((value #>> '{}')::int) FROM evidence.claims"
                    " WHERE entity_type = 'nearby_place' AND attribute = 'walk_minutes'"
                    " AND status = 'accepted' GROUP BY entity_id"
                )
            ).all()
        )
        shown_ids = set(
            c.execute(text("SELECT place_id FROM content.v_published_places")).scalars()
        )
        counts = c.execute(
            text(
                "SELECT h.slug, r.output_summary->'counts' FROM pipeline.agent_runs r"
                " JOIN core.hotels h ON h.id = r.hotel_id WHERE r.agent_role = 'places'"
                " AND r.status = 'succeeded' ORDER BY h.slug, r.started_at"
            )
        ).all()
        excerpts = list(
            c.execute(
                text(
                    "SELECT evidence_excerpt FROM evidence.claims WHERE entity_type = 'nearby_place'"
                    " AND length(evidence_excerpt) >= 25"
                )
            ).scalars()
        )
    demoted = sorted(s for s in published_before if after.get(s) != "published")
    assert not demoted, demoted  # optional fields never move a hotel's status
    assert all(r.walk_minutes <= cfg.window_minutes for r in shown)
    assert shown_ids <= set(accepted_walk), "every shown place rests on an accepted walk claim"
    assert all(accepted_walk[i] <= cfg.window_minutes for i in shown_ids)
    per = Counter((r.slug, r.kind) for r in shown)
    caps = {k: v.max for k, v in cfg.categories.items()}
    for (slug, kind), n in per.items():
        if kind in caps:
            assert n <= caps[kind], (slug, kind, n)
    assert all(r.inspection_grade in (None, "A") for r in shown if r.kind == "restaurant")
    pages = "".join(p.read_text(errors="ignore") for p in site_dir.rglob("*.html"))
    assert not [x for x in excerpts if x in pages]

    by_hotel = dict(counts)  # the latest places run per hotel
    fields = ("found", "matched", "shown", "single_source", "osm_only")
    table = [
        "## Spec 15 live: places per hotel and category",
        "",
        "| hotel | category | " + " | ".join(fields) + " |",
        "|---|---|" + "---|" * len(fields),
        *(
            f"| {slug} | {kind} | " + " | ".join(str(c[kind][f]) for f in fields) + " |"
            for slug, c in sorted(by_hotel.items())
            for kind in sorted(c)
        ),
    ]
    e2e.sections.append("\n".join(table))
    kinds = sorted({r.kind for r in shown})
    slugs = sorted({r.slug for r in shown})
    lines = [
        "# Spec 15 live: local places on the seed hotels",
        "",
        f"hotels published: {len(published_before)}; with places shown: {len(slugs)}; places shown: {len(shown)}",
        "",
        "| hotel | " + " | ".join(kinds) + " |",
        "|---|" + "---|" * len(kinds),
        *(f"| {s} | " + " | ".join(str(per[(s, k)]) for k in kinds) + " |" for s in slugs),
        "",
        *table,
    ]
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n")
    e2e.counts = {"places_shown": len(shown), "hotels_with_places": len(slugs)}
