"""Spec 18, live (replays its recording, $0; `make e2e-record SCENARIO=18` re-records, ~$1.5):
editorial review aspects on 3 published seed hotels, in a throwaway copy of the frozen
development database (`tests/e2e/recording.py`).

`hotels run` on queued hotels only (none are queued: stray tasks are deleted) so the work is the
aspects pass and the summary drain, nothing else: the room and places passes are switched off
and the run budget is capped at the scenario's estimate. Then the last review run of one of them
is aged 181 days in SQL and the run repeats.

Asserts: every hotel still published; every stored quote literally in its snapshot (code check);
no `review_aspects` row with fewer than two sources or inconsistent counts; the second pass only
adds (old rows intact); no stored text on any built page; no snapshot of a guest-review platform.
Setup problems FAIL (never skip). The report goes to `E2ERun.sections` (so `var/e2e/report.md`)
and `var/e2e/18_review_aspects_live.md`: counts, never text.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from e2e.recording import Recorded, scenario_db
from e2e.scenario_registry import E2E_DIR, N_HOTELS, E2ERun, scenario, web_url
from pass_skips import skip_passes
from sqlalchemy import Engine, text
from typer.testing import CliRunner

from nychotels.cli import app
from nychotels.domain.text import quote_in_text
from nychotels.pipeline.orchestrator import RunOptions
from nychotels.settings import Settings, load_settings, load_sources
from nychotels.sources.snapshots import SnapshotStore

CAP_USD = 1.5
AGED = 1  # of the N_HOTELS run first
REPORT = E2E_DIR / "18_review_aspects_live.md"


def one(engine: Engine, sql: str) -> int:
    with engine.connect() as c:
        return int(c.execute(text(sql)).scalar_one())


def _settings() -> Settings:
    settings = load_settings()
    return settings.model_copy(
        update={"budgets": settings.budgets.model_copy(update={"run_usd": CAP_USD})}
    )


@scenario("review_aspects_live", mode="live", est_cost_usd=CAP_USD)
def test_review_aspects_live(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, e2e: E2ERun) -> None:
    skip_passes(monkeypatch, "room", "places")
    with scenario_db("18_review_aspects", monkeypatch) as rec:
        _body(rec, tmp_path, monkeypatch, e2e)


def _body(rec: Recorded, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, e2e: E2ERun) -> None:
    engine, url = rec.engine, rec.url
    started = datetime.now(UTC)

    with engine.connect() as c:
        slugs = list(
            c.execute(
                text("SELECT slug FROM core.hotels WHERE status = 'published' ORDER BY slug")
            ).scalars()
        )
    assert len(slugs) >= N_HOTELS, (
        f"{len(slugs)} published hotels in the dev database: need at least {N_HOTELS}"
    )
    slugs = slugs[:N_HOTELS]  # paid: the first N in slug order, as the scoped run picks them
    with engine.begin() as c:  # the copy is throwaway: stray queued work must not run or spend
        c.execute(text("DELETE FROM pipeline.tasks WHERE status IN ('queued', 'running')"))
        c.execute(text("DELETE FROM private.observations"))  # a clean start in the copy
        c.execute(text("DELETE FROM content.review_aspects"))
        c.execute(text("DELETE FROM pipeline.agent_runs WHERE agent_role = 'review'"))

    first = rec.run("first", RunOptions(queued_only=True, limit=N_HOTELS), _settings())
    assert not first.failed, first.failed
    assert all(r.error is None for r in first.aspects), [r.slug for r in first.aspects if r.error]
    assert {r.slug for r in first.aspects} == set(slugs)  # the first N due hotels
    with engine.connect() as c:
        before = [
            tuple(r)
            for r in c.execute(
                text(
                    "SELECT id, hotel_id, snapshot_id, md5(evidence_quote), theme::text"
                    " FROM private.observations ORDER BY id"
                )
            )
        ]

    aged = slugs[:AGED]  # age these hotels' review runs by 181 days (both ends: latency_ms)
    with engine.begin() as c:
        c.execute(
            text(
                "UPDATE pipeline.agent_runs SET started_at = started_at - interval '181 days',"
                " ended_at = ended_at - interval '181 days' WHERE agent_role = 'review'"
                " AND hotel_id IN (SELECT id FROM core.hotels WHERE slug = ANY(:s))"
            ),
            {"s": aged},
        )
    second = rec.run("second", RunOptions(queued_only=True, limit=AGED), _settings())
    assert not second.failed, second.failed
    assert {r.slug for r in second.aspects} == set(aged)  # only the aged hotels

    with engine.connect() as c:
        run_ids = list(
            c.execute(
                text("SELECT id FROM pipeline.agent_runs WHERE pipeline_run_id = ANY(:r)"),
                {"r": [first.pipeline_run_id, second.pipeline_run_id]},
            ).scalars()
        )
        e2e.charge_runs(c, run_ids)
        after_status = dict(c.execute(text("SELECT slug, status::text FROM core.hotels")).all())
        after = [
            tuple(r)
            for r in c.execute(
                text(
                    "SELECT id, hotel_id, snapshot_id, md5(evidence_quote), theme::text"
                    " FROM private.observations ORDER BY id"
                )
            )
        ]
        stored = c.execute(
            text("SELECT o.snapshot_id, o.paraphrase, o.evidence_quote FROM private.observations o")
        ).all()
        bad_counts = c.execute(
            text(
                "SELECT count(*) FROM content.review_aspects WHERE sources < 2"
                " OR positive + negative + neutral < sources"
                " OR contested <> (positive > 0 AND negative > 0)"
            )
        ).scalar_one()
        per_hotel = c.execute(
            text(
                "SELECT h.slug, count(DISTINCT o.snapshot_id) AS pages, count(o.id) AS observations,"
                " (SELECT count(*) FROM content.review_aspects a WHERE a.hotel_id = h.id) AS shown,"
                " (SELECT count(*) FROM content.review_aspects a WHERE a.hotel_id = h.id"
                "   AND a.contested) AS mixed,"
                " (SELECT count(DISTINCT theme) FROM private.observations x"
                "   WHERE x.hotel_id = h.id) AS themes,"
                " (SELECT count(*) FROM content.hotel_summaries s WHERE s.hotel_id = h.id"
                "   AND s.status = 'published') AS summaries"
                " FROM core.hotels h LEFT JOIN private.observations o ON o.hotel_id = h.id"
                " WHERE h.status = 'published' GROUP BY h.id, h.slug ORDER BY h.slug"
            )
        ).all()
        platforms = set(load_sources().guest_review_domains)
        fetched = {
            r[0]
            for r in c.execute(
                text(
                    "SELECT DISTINCT s.domain FROM evidence.snapshots sn"
                    " JOIN evidence.sources s ON s.id = sn.source_id WHERE sn.retrieved_at >= :t"
                ),
                {"t": started},
            )
        }
        store = SnapshotStore(c, load_sources())
        unfounded = [sid for sid, _p, quote in stored if not quote_in_text(quote, store.text(sid))]
        dropped_runs = c.execute(
            text(
                "SELECT count(*) FROM pipeline.agent_runs WHERE agent_role = 'summarizer'"
                " AND pipeline_run_id = ANY(:r)"
            ),
            {"r": [first.pipeline_run_id, second.pipeline_run_id]},
        ).scalar_one()

    assert {s: after_status[s] for s in slugs} == dict.fromkeys(slugs, "published")
    assert not unfounded, f"{len(unfounded)} stored quote(s) are not literally in their snapshot"
    assert bad_counts == 0
    assert after[: len(before)] == before, "the second pass changed or removed an old row"
    assert len(after) >= len(before)
    for domain in fetched:
        assert not any(domain == p or domain.endswith(f".{p}") for p in platforms), domain

    site_dir = tmp_path / "dist"
    monkeypatch.setenv(
        "DATABASE_URL_WEB",
        web_url(url, "SELECT theme FROM content.v_published_review_aspects LIMIT 1"),
    )
    built = CliRunner().invoke(app, ["site", "build", "--out", str(site_dir)])
    assert built.exit_code == 0, built.output
    all_text = "".join(p.read_text(errors="ignore") for p in site_dir.rglob("*") if p.is_file())
    leaks = sum(
        1
        for _sid, para, quote in stored
        if len(quote) >= 25 and (quote in all_text or para in all_text)
    )
    assert leaks == 0, f"{leaks} stored text(s) appear on built pages"  # counts only: no text

    cost = e2e.cost_usd
    shown = sum(r.shown for r in per_hotel)
    mixed = sum(r.mixed for r in per_hotel)
    hidden = sum(max(r.themes - r.shown, 0) for r in per_hotel)
    block = [
        "## Spec 18 live: review aspects",
        "",
        f"hotels {len(slugs)}; second pass worked {len(aged)} aged; cost ${cost:.2f}; "
        f"summaries produced {dropped_runs // 2} (writer+judge runs {dropped_runs})",
        "",
        "| hotel | pages | observations | themes shown | mixed | observed themes hidden |",
        "|---|---|---|---|---|---|",
        *(
            f"| {r.slug} | {r.pages} | {r.observations} | {r.shown} | {r.mixed} | "
            f"{max(r.themes - r.shown, 0)} |"
            for r in per_hotel
        ),
        "",
        f"totals: observations {len(after)} (first pass {len(before)}), themes shown {shown}, "
        f"hidden {hidden}, mixed {mixed}; dropped bad quotes "
        f"{sum(r.dropped_quotes for r in [*first.aspects, *second.aspects])}",
    ]
    e2e.sections.append("\n".join(block))
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(block) + "\n")
    e2e.counts = {
        "hotels": len(slugs),
        "observations": len(after),
        "themes_shown": shown,
        "mixed": mixed,
    }
