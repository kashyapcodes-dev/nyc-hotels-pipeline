"""Spec 14, live (replays its recording, $0; `make e2e-record SCENARIO=14` re-records, ~$1.5,
within the spec's $10 cap with the eval recordings): the room agent on 3 published seed hotels,
in a throwaway copy of the frozen development database (`tests/e2e/recording.py`).

`hotels run --hotel <slug>` works the `room` role on each (the aspects, summary and places
passes are off; optional-field rule: no status change), and the site is built.

Asserts: no hotel leaves `published`; every stored room value parses with its value model;
every `verified` room type has an accepted name and size; no room claim rests on a page off the
hotel's own site; no excerpt on built pages. A report (room types per hotel, verified count,
fields found, cost) goes to `var/e2e/`.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest
from e2e.recording import Recorded, scenario_db
from e2e.scenario_registry import E2E_DIR, N_HOTELS, E2ERun, recording, scenario, web_url
from pass_skips import skip_passes
from sqlalchemy import text
from typer.testing import CliRunner

from evals.spend import Ledger
from nychotels.cli import app
from nychotels.domain.fields import get_field
from nychotels.domain.models import EntityType
from nychotels.pipeline.orchestrator import RunOptions
from nychotels.settings import load_settings

ROOM_ATTRIBUTES = ("name", "sq_ft", "bed_config", "max_occupancy")
REPORT = E2E_DIR / "14_room_agent_live.md"
SPEC_CAP_USD = 10.0


@scenario("room_agent_live", mode="live", est_cost_usd=1.5)
def test_room_agent_live(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, e2e: E2ERun) -> None:
    if (
        recording()
    ):  # headroom: the spec's $10 less the eval recordings (var/evals/spend-spec14.json)
        spent = Ledger().total()
        if spent + 1.5 > SPEC_CAP_USD:
            pytest.fail(f"spec 14 spend ${spent:.2f} leaves no room for the ~$1.5 recording")
    skip_passes(monkeypatch, "aspects", "summary", "places")
    with scenario_db("14_room_agent", monkeypatch) as rec:
        _body(rec, tmp_path, monkeypatch, e2e)


def _body(rec: Recorded, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, e2e: E2ERun) -> None:
    engine = rec.engine
    with engine.connect() as c:
        published_before = set(
            c.execute(text("SELECT slug FROM core.hotels WHERE status = 'published'")).scalars()
        )
    if not published_before:
        pytest.fail("no published hotels in the development database", pytrace=False)

    picked = sorted(published_before)[:N_HOTELS]
    for slug in picked:  # scoped: never a run over the whole copy
        summary = rec.run(f"run-{slug}", RunOptions(hotel=slug))
        assert not summary.failed, summary.failed

    site_dir = tmp_path / "dist"
    monkeypatch.setenv("DATABASE_URL_WEB", web_url(rec.url))
    built = CliRunner().invoke(app, ["site", "build", "--out", str(site_dir)])
    assert built.exit_code == 0, built.output

    with engine.connect() as c:
        e2e.charge_runs(
            c,
            list(
                c.execute(
                    text(
                        "SELECT id FROM pipeline.agent_runs WHERE started_at > now() - '6h'::interval"
                    )
                ).scalars()
            ),
        )
        after = dict(c.execute(text("SELECT slug, status::text FROM core.hotels")).all())
        rooms = c.execute(
            text(
                "SELECT r.id, h.slug, r.name, r.status::text AS status, r.sq_ft_min, r.sq_ft_max,"
                " r.bed_config::text AS bed, r.max_occupancy FROM core.room_types r"
                " JOIN core.hotels h ON h.id = r.hotel_id ORDER BY h.slug, r.name"
            )
        ).all()
        accepted = c.execute(
            text(
                "SELECT entity_id, attribute, value FROM evidence.claims"
                " WHERE entity_type = 'room_type' AND status = 'accepted'"
            )
        ).all()
        off_site = c.execute(
            text(
                "SELECT count(*) FROM evidence.claims c JOIN evidence.snapshots s ON s.id = c.snapshot_id"
                " JOIN evidence.sources so ON so.id = s.source_id"
                " JOIN evidence.claims u ON u.hotel_id = c.hotel_id AND u.attribute = 'official_url'"
                " AND u.status = 'accepted'"
                " WHERE c.entity_type = 'room_type' AND so.trust_tier > 1"
            )
        ).scalar_one()
        found = Counter(
            c.execute(
                text(
                    "SELECT attribute FROM evidence.claims WHERE entity_type = 'room_type'"
                    " OR attribute = 'last_renovation_year'"
                )
            ).scalars()
        )
        excerpts = list(
            c.execute(
                text(
                    "SELECT c.evidence_excerpt FROM evidence.claims c"
                    " JOIN core.hotels h ON h.id = c.hotel_id"
                    " WHERE (c.entity_type = 'room_type' OR c.attribute = 'last_renovation_year')"
                    " AND length(c.evidence_excerpt) >= 25"
                    " AND c.evidence_excerpt <> h.name"  # the published name is not prose
                )
            ).scalars()
        )
    demoted = sorted(s for s in published_before if after.get(s) != "published")
    assert not demoted, demoted  # room facts never move a hotel's status
    for row in accepted:  # every accepted value parses with its value model
        get_field(EntityType.ROOM_TYPE, row.attribute).parse(row.value)
    by_room: dict[object, set[str]] = {}
    for row in accepted:
        by_room.setdefault(row.entity_id, set()).add(row.attribute)
    for r in rooms:
        if r.status == "verified":
            assert {"name", "sq_ft"} <= by_room.get(r.id, set()), r.name
    assert off_site == 0, "room claims rest on tier-1 official pages only"
    pages = "".join(p.read_text(errors="ignore") for p in site_dir.rglob("*.html"))
    assert not [x for x in excerpts if x in pages]

    verified = [r for r in rooms if r.status == "verified"]
    per_hotel = Counter(r.slug for r in rooms)
    lines = [
        "# Spec 14 live: room agent on the seed hotels",
        "",
        f"hotels published before: {len(published_before)}; with room types: {len(per_hotel)}",
        f"room types: {len(rooms)}; verified: {len(verified)}",
        "",
        "| fact | claims written |",
        "|---|---|",
        *(f"| {a} | {found[a]} |" for a in (*ROOM_ATTRIBUTES, "last_renovation_year")),
        "",
        "| hotel | room types | verified |",
        "|---|---|---|",
        *(
            f"| {s} | {n} | {sum(1 for r in verified if r.slug == s)} |"
            for s, n in sorted(per_hotel.items())
        ),
        "",
        f"model: {load_settings().models['room_extract'].model}",  # type: ignore[index]
    ]
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n")
    e2e.counts = {
        "room_types": len(rooms),
        "verified": len(verified),
        "hotels_with_rooms": len(per_hotel),
    }
