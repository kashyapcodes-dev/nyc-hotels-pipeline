"""Spec 13, live (replays its recording, $0; `make e2e-record SCENARIO=13` re-records, ~$1.5):
details on 3 published seed hotels, then a forced refresh on those 3, in a throwaway copy of
the frozen development database (`tests/e2e/recording.py`).

`hotels run --hotel <slug>` on the first 3 published seed hotels (details only: the room,
aspects, summary and places passes are off; optional-field rule: no status change), then
`hotels refresh --force-expire room_count,check_in_time --hotel <slug>` on those of them with an
accepted value.

Asserts: every hotel is still published unless refresh legitimately failed it; accepted
details values parse with their value models (site checks live in the website repo). A report (fields found per attribute,
accept rate, refresh outcomes, cost) goes to `var/e2e/`.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest
from e2e.recording import model, scenario_db
from e2e.scenario_registry import (
    E2E_DIR,
    N_HOTELS,
    E2ERun,
    published_seed_slugs,
    scenario,
)
from pass_skips import skip_passes
from sqlalchemy import text

from nychotels.domain.fields import get_field
from nychotels.domain.models import EntityType
from nychotels.pipeline import refresh as refresh_mod
from nychotels.pipeline.orchestrator import RunOptions
from nychotels.settings import load_settings

DETAILS = ("brand", "room_count", "check_in_time", "check_out_time", "pets_allowed")
FORCED = ["room_count", "check_in_time"]


@scenario("fields_refresh_live", mode="live", est_cost_usd=1.5)
def test_fields_refresh_live(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, e2e: E2ERun) -> None:
    skip_passes(monkeypatch, "room", "aspects", "summary", "places")
    with scenario_db("13_fields_refresh", monkeypatch) as rec:
        engine = rec.engine
        with engine.connect() as c:
            seed_slugs = list(
                c.execute(
                    text("SELECT slug FROM core.hotels WHERE seed_batch = 'seed20' ORDER BY slug")
                ).scalars()
            )
            published_before = set(
                c.execute(text("SELECT slug FROM core.hotels WHERE status = 'published'")).scalars()
            )
            picked = published_seed_slugs(c)[:N_HOTELS]
        if not published_before:
            pytest.fail("no published hotels in the development database", pytrace=False)
        assert len(seed_slugs) == 20

        for slug in picked:  # scoped: never a run over the whole copy
            summary = rec.run(f"run-{slug}", RunOptions(hotel=slug))
            assert not summary.failed, summary.failed

        with engine.connect() as c:
            accepted = c.execute(
                text(
                    "SELECT h.slug, c.attribute, c.value FROM evidence.claims c"
                    " JOIN core.hotels h ON h.id = c.hotel_id"
                    " WHERE c.attribute = ANY(:a) AND c.status = 'accepted' AND h.slug = ANY(:s)"
                    " ORDER BY 1, 2"
                ),
                {"a": list(DETAILS), "s": picked},
            ).all()
            gathered = Counter(
                c.execute(
                    text(
                        "SELECT c.attribute FROM evidence.claims c"
                        " JOIN core.hotels h ON h.id = c.hotel_id"
                        " WHERE c.attribute = ANY(:a) AND h.slug = ANY(:s)"
                    ),
                    {"a": list(DETAILS), "s": picked},
                ).scalars()
            )
            best = {  # per hotel and field: the furthest status any claim reached
                (r.slug, r.attribute): r.status
                for r in c.execute(
                    text(
                        "SELECT DISTINCT ON (h.slug, c.attribute) h.slug, c.attribute,"
                        " c.status::text AS status FROM evidence.claims c"
                        " JOIN core.hotels h ON h.id = c.hotel_id"
                        " WHERE c.attribute = ANY(:a) AND h.slug = ANY(:s)"
                        " ORDER BY h.slug, c.attribute, c.status = 'accepted' DESC,"
                        " c.status = 'verified' DESC, c.confidence DESC"
                    ),
                    {"a": list(DETAILS), "s": picked},
                )
            }
        for row in accepted:  # every accepted value parses with its value model
            get_field(EntityType.HOTEL, row.attribute).parse(row.value)
        by_attr = Counter(r.attribute for r in accepted)
        targets = sorted({r.slug for r in accepted if r.attribute in FORCED})

        outcomes: list[str] = []
        for slug in targets:
            refresh_mod.force_expire(engine, FORCED, slug)
            out = rec.refresh(f"refresh-{slug}", refresh_mod.RefreshOptions(hotel=slug))
            assert not out.failed, out.failed
            outcomes += [
                f"{h.slug}: rechecked {h.rechecked}, renewed {h.renewed}, "
                f"regathered {', '.join(h.regathered) or '-'} -> {h.status.value}"
                for h in out.hotels
            ]

        with engine.connect() as c:
            e2e.charge_runs(
                c,
                list(
                    c.execute(
                        text(
                            "SELECT id FROM pipeline.agent_runs"
                            " WHERE started_at > now() - '6h'::interval"
                        )
                    ).scalars()
                ),
            )
            after = dict(c.execute(text("SELECT slug, status::text FROM core.hotels")).all())
    demoted = sorted(s for s in published_before if after.get(s) != "published")
    assert set(demoted) <= set(targets), demoted  # only refresh may legitimately demote

    lines = [
        "# Spec 13 live: details + forced refresh",
        "",
        f"hotels published before: {len(published_before)}; details run on: {', '.join(picked)}",
        "",
        "| attribute | claims | accepted | accept rate (of hotels run) |",
        "|---|---|---|---|",
        *(
            f"| {a} | {gathered[a]} | {by_attr[a]} | {by_attr[a] / len(picked):.0%} |"
            for a in DETAILS
        ),
        "",
        f"| hotel | {' | '.join(DETAILS)} |",
        f"|---|{'---|' * len(DETAILS)}",
        *(f"| {h} | {' | '.join(best.get((h, a), '-') for a in DETAILS)} |" for h in picked),
        "",
        f"refresh ({','.join(FORCED)}) on: {', '.join(targets) or '-'}",
        *(f"- {o}" for o in outcomes),
        f"demoted: {', '.join(demoted) or 'none'}",
        f"model: {load_settings().models['details_extract'].model}",  # type: ignore[index]
    ]
    report = E2E_DIR / f"13_fields_refresh_live.{model()}.md"  # one per model, to compare
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("\n".join(lines) + "\n")
    e2e.counts = {
        "accepted_details": len(accepted),
        "refreshed": len(targets),
        "demoted": len(demoted),
    }
