"""Spec 17, live (replays its recording, $0; `make e2e-record SCENARIO=17` re-records, ~$1.5):
mandatory and pet fees for 3 published seed hotels through the `details` role, in a throwaway
copy of the frozen development database (`tests/e2e/recording.py`).

The seed hotels are already published there, and most had a `details` task long ago. So the
scenario enqueues a `details` task directly for each seed hotel, restricted (payload `refresh`)
to `mandatory_fee` and `pet_fee`, then runs the orchestrator on queued hotels only:
details -> verifier -> gate. The room, aspects, places and summary passes are switched off so nothing
unrelated can spend (the run budget is also capped at the scenario's estimate).

Asserts: every hotel is still published; every accepted fee claim parses with its value model
and its projected columns equal it; every accepted `none` has a quote that itself says no such
fee exists; no excerpt text on built pages; the tax lines on every page match the committed
config for the build date. Setup problems FAIL (never skip). A report goes to the runner's
report (`E2ERun.sections`) and to `var/e2e/17_fees_taxes_live.md`.
"""

from __future__ import annotations

import html
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from e2e.recording import Recorded, scenario_db
from e2e.scenario_registry import E2E_DIR, N_HOTELS, E2ERun, scenario, web_url
from pass_skips import skip_passes
from sqlalchemy import Engine, text
from typer.testing import CliRunner

from nychotels.cli import app
from nychotels.domain.fees import none_phrase
from nychotels.domain.fields import get_field
from nychotels.domain.models import AgentRole, EntityType
from nychotels.domain.taxes import effective_rules
from nychotels.pipeline.orchestrator import RunOptions
from nychotels.pipeline.taskqueue import refresh as enqueue_refresh
from nychotels.settings import load_settings, load_tax_rules
from nychotels.store.hotel_repo import HotelRepo

FEES = ("mandatory_fee", "pet_fee")
CAP_USD = 1.5
REPORT = E2E_DIR / "17_fees_taxes_live.md"


def one(engine: Engine, sql: str) -> int:
    with engine.connect() as c:
        return int(c.execute(text(sql)).scalar_one())


@scenario("fees_taxes_live", mode="live", est_cost_usd=CAP_USD)
def test_fees_taxes_live(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, e2e: E2ERun) -> None:
    skip_passes(monkeypatch, "room", "aspects", "summary", "places")
    with scenario_db("17_fees_taxes", monkeypatch) as rec:
        _body(rec, tmp_path, monkeypatch, e2e)


def _body(rec: Recorded, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, e2e: E2ERun) -> None:
    engine, url = rec.engine, rec.url

    with engine.connect() as c:
        slugs = list(
            c.execute(
                text("SELECT slug FROM core.hotels WHERE status = 'published' ORDER BY slug")
            ).scalars()
        )
    assert slugs, "no published hotels in the dev database: nothing to gather fees for"
    slugs = slugs[:N_HOTELS]  # paid: a few hotels only

    with engine.begin() as c:  # the copy is throwaway: stray queued work must not run or spend
        c.execute(text("DELETE FROM pipeline.tasks WHERE status IN ('queued', 'running')"))
    for slug in slugs:  # a details task for fees only, whatever earlier tasks did
        with engine.connect() as c:
            hid = HotelRepo(c).get_by_slug(slug).id
        enqueue_refresh(
            engine, hid, AgentRole.DETAILS, list(FEES), claim_ids=(), pipeline_run_id=None
        )
    queued = one(
        engine,
        "SELECT count(*) FROM pipeline.tasks WHERE status = 'queued' AND agent_role = 'details'",
    )
    assert queued == len(slugs), f"expected {len(slugs)} queued details tasks, queued {queued}"

    settings = load_settings()
    settings = settings.model_copy(
        update={"budgets": settings.budgets.model_copy(update={"run_usd": CAP_USD})}
    )
    summary = rec.run("run", RunOptions(queued_only=True), settings)
    assert not summary.failed, summary.failed

    with engine.connect() as c:
        e2e.charge_runs(
            c,
            list(
                c.execute(
                    text("SELECT id FROM pipeline.agent_runs WHERE pipeline_run_id = :r"),
                    {"r": summary.pipeline_run_id},
                ).scalars()
            ),
        )
        after = dict(c.execute(text("SELECT slug, status::text FROM core.hotels")).all())
        claims = c.execute(
            text(
                "SELECT h.slug, cl.attribute, cl.status::text AS status, cl.value,"
                " cl.evidence_excerpt AS excerpt FROM evidence.claims cl"
                " JOIN core.hotels h ON h.id = cl.hotel_id"
                " WHERE cl.attribute = ANY(:a) ORDER BY 1, 2"
            ),
            {"a": list(FEES)},
        ).all()
        projected = {
            r.slug: r
            for r in c.execute(
                text(
                    "SELECT slug, mandatory_fee_kind::text AS mk, mandatory_fee_amount_usd AS ma,"
                    " pet_fee_kind::text AS pk, pet_fee_amount_usd AS pa FROM core.hotels"
                )
            )
        }
    assert {s: after[s] for s in slugs} == dict.fromkeys(slugs, "published")

    accepted = [r for r in claims if r.status == "accepted"]
    for r in accepted:  # every accepted value is within its value model ...
        fee = get_field(EntityType.HOTEL, r.attribute).parse(r.value)
        row = projected[r.slug]  # ... and the projected columns equal the accepted claim
        key = "m" if r.attribute == "mandatory_fee" else "p"
        kind, amount = getattr(row, f"{key}k"), getattr(row, f"{key}a")
        assert kind == fee.kind.value, (r.slug, r.attribute)
        assert (amount is None) == (fee.amount_usd is None), (r.slug, r.attribute)
        if amount is not None:
            assert Decimal(amount) == fee.amount_usd, (r.slug, r.attribute)
        if fee.kind.value == "none":  # silence is not a quote: the page itself must say so
            assert none_phrase(r.attribute, r.excerpt) is not None, (r.slug, r.attribute)
    for slug in slugs:  # no accepted claim -> NULL columns
        have = {r.attribute for r in accepted if r.slug == slug}
        assert (projected[slug].mk is not None) == ("mandatory_fee" in have), slug
        assert (projected[slug].pk is not None) == ("pet_fee" in have), slug

    site_dir = tmp_path / "dist"
    monkeypatch.setenv(
        "DATABASE_URL_WEB",
        web_url(url, "SELECT mandatory_fee_kind FROM content.v_published_hotels LIMIT 1"),
    )
    built = CliRunner().invoke(app, ["site", "build", "--out", str(site_dir)])
    assert built.exit_code == 0, built.output
    pages = {s: (site_dir / "hotels" / s / "index.html").read_text(encoding="utf-8") for s in slugs}
    all_text = "".join(p.read_text(errors="ignore") for p in site_dir.rglob("*") if p.is_file())
    for r in claims:  # no excerpt text on any page
        for line in (ln.strip() for ln in r.excerpt.splitlines()):
            assert len(line) < 25 or html.escape(line) not in all_text, (r.slug, r.attribute)
    expected = [f"{t.label}: {t.display}" for t in effective_rules(load_tax_rules(), date.today())]
    assert expected, "no tax rule is in force today: tax_rules.yaml needs a new row"
    for slug, page in pages.items():
        for line in expected:
            assert html.escape(line) in page, (slug, line)

    gathered = Counter(r.attribute for r in claims)
    got = Counter(r.attribute for r in accepted)
    nones = sum(
        get_field(EntityType.HOTEL, r.attribute).parse(r.value).kind.value == "none"
        for r in accepted
    )
    shapes = ", ".join(f"{k} {v}" for k, v in sorted(summary.fee_shapes.items())) or "none"
    block = [
        "## Spec 17 live: fees and taxes",
        "",
        f"hotels {len(slugs)}; details tasks queued {queued}",
        "",
        "| attribute | claims | accepted | accept rate (of published) | not verified |",
        "|---|---|---|---|---|",
        *(
            f"| {a} | {gathered[a]} | {got[a]} | {got[a] / len(slugs):.0%} | {len(slugs) - got[a]} |"
            for a in FEES
        ),
        "",
        f"accepted `none`: {nones}; rejected unsupported shapes: {shapes}",
        f"tax lines on every page ({date.today()}): {len(expected)}",
    ]
    e2e.sections.append("\n".join(block))
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(block) + "\n")
    e2e.counts = {
        "hotels": len(slugs),
        "mandatory_accepted": got["mandatory_fee"],
        "pet_accepted": got["pet_fee"],
        "none": nones,
    }
