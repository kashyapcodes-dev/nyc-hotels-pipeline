"""Presentation: every printed block of the CLI that is more than a line or two.

Counts and our own prose only, never fetched page text (CLAUDE.md invariant).
"""

from __future__ import annotations

import typer

from nychotels.harness.tracing import session_url, trace_url
from nychotels.pipeline import airports as airports_mod
from nychotels.pipeline.aspects import AspectsReport
from nychotels.pipeline.refresh import RefreshSummary
from nychotels.pipeline.roles import TaskOutcome
from nychotels.pipeline.run_report import RunSummary
from nychotels.pipeline.summaries import SummaryReport
from nychotels.settings import Settings
from nychotels.sources import locate
from nychotels.sources.geocode import Geocode
from nychotels.sources.places import RefreshReport


def print_outcome(role: str, out: TaskOutcome) -> None:
    status = "ok" if out.ok else f"failed ({out.error})"
    verdicts = " ".join(f"{v}={n}" for v, n in sorted(out.verdicts.items())) or "-"
    typer.echo(
        f"{role:<8} {status}  claims {out.claims_written}  rejected {out.claims_rejected}  "
        f"verdicts {verdicts}  cost ${out.cost_usd:.4f}"
    )
    for r in out.rejections:
        typer.echo(f"  rejected {r.attribute}: {r.reason}")
    for n in out.notes:
        typer.echo(f"  note: {n}")


def print_summary(summary: RunSummary, settings: Settings) -> None:
    per = summary.cost_per_published
    typer.echo(
        f"gathered {summary.gathered}  verified {summary.verified}  "
        f"published {summary.published}  needs review {summary.needs_review}  "
        f"rejected {summary.rejected}  escalated tasks {summary.escalated}"
    )
    typer.echo(
        f"cost ${summary.cost_usd:.4f}  per published hotel {'-' if per is None else f'${per:.4f}'}"
    )
    for d in summary.decisions:
        failing = f"  failing: {', '.join(d.failing)}" if d.failing else ""
        typer.echo(f"  {d.slug:<40} {d.decision.value:<18} {d.confidence:.3f}{failing}")
    for slug, error in summary.failed.items():
        typer.echo(f"  {slug:<40} failed: {error}", err=True)
    if summary.roomed:
        typer.echo(f"room pass: {summary.roomed} hotel(s)")
    if summary.placed:
        typer.echo(f"places pass: {summary.placed} hotel(s)")
    if summary.places_note:
        typer.echo(summary.places_note, err=True)
    if summary.airports_note:
        typer.echo(summary.airports_note, err=True)
    if summary.airports:
        print_airports(airports_mod.ComputeReport(hotels=summary.airports))
    if summary.unknown_brands:
        typer.echo(f"unknown brands rejected: {summary.unknown_brands} (extend config/brands.yaml)")
    echo_fee_shapes(summary.fee_shapes)
    print_aspects(summary.aspects, summary.aspects_recomputed)
    for r in summary.summaries:
        print_hotel_summary(r)
    if summary.budget_exhausted:
        cap = summary.stopped_by or "run budget"
        typer.echo(f"stopped at the {cap}: queued tasks resume on the next run", err=True)
    run_id = str(summary.pipeline_run_id)
    url = session_url(run_id, settings.runtime.langfuse_public_base_url)
    typer.echo(f"session: {url or run_id}")
    for slug, trace_id in summary.traces.items():
        url = trace_url(trace_id, settings.runtime.langfuse_public_base_url)
        typer.echo(f"trace {slug}: {url or trace_id}")


def print_aspects(reports: list[AspectsReport], recomputed: int) -> None:
    """Per-hotel aspects line and totals (spec 18): counts only, never page text."""
    if not reports and not recomputed:
        return
    typer.echo(f"aspects: recomputed {recomputed} hotel(s) (free)")
    for r in reports:
        if r.skipped:
            typer.echo(f"aspects {r.slug}: skipped ({r.skipped})")
            continue
        state = f"error: {r.error}" if r.error else "ok"
        typer.echo(
            f"aspects {r.slug}: {state}  pages {r.pages}  observations kept {r.observations}  "
            f"dropped (bad quote) {r.dropped_quotes}  themes shown {r.themes_shown}  "
            f"mixed {r.mixed}  cost ${r.cost_usd:.4f}"
        )
    if reports:
        typer.echo(
            f"aspects total: hotels {len(reports)}  pages {sum(r.pages for r in reports)}  "
            f"observations kept {sum(r.observations for r in reports)}  "
            f"dropped (bad quote) {sum(r.dropped_quotes for r in reports)}  "
            f"cost ${sum(r.cost_usd for r in reports):.4f}"
        )


def echo_fee_shapes(shapes: dict[str, int]) -> None:
    """Fee claims rejected as an unsupported shape (spec 17), so the owner can see what to widen."""
    if shapes:
        counted = ", ".join(f"{k} {v}" for k, v in sorted(shapes.items()))
        typer.echo(f"fee shapes rejected: {counted}")


def print_hotel_summary(r: SummaryReport) -> None:
    """Statements are our own prose (safe to show); counts only otherwise."""
    drops = " ".join(f"{k.value}={v}" for k, v in sorted(r.dropped.items())) or "none"
    fails = " ".join(f"{k.value}={v}" for k, v in sorted(r.failures.items())) or "none"
    score = "-" if r.grounding_score is None else f"{r.grounding_score:.3f}"
    state = "published" if r.published else f"no summary ({r.error or 'nothing survived'})"
    typer.echo(
        f"summary {r.slug}: {state}  statements {len(r.statements)}  citations "
        f"facts {r.fact_citations} pages {r.editorial_citations}  grounding {score}  "
        f"check failures {fails}  dropped {drops}  pages {r.pages} observations {r.observations}  "
        f"cost ${r.cost_usd:.4f}"
    )
    for i, line in enumerate(r.statements, start=1):
        typer.echo(f"    {i}. {line}")


def print_airports(report: airports_mod.ComputeReport) -> None:
    for h in report.hotels:
        detail = f"failed: {h.error}" if h.error else f"rows {h.rows}  no route {h.no_route}"
        typer.echo(f"  {h.slug:<40} {detail}", err=bool(h.error))
    typer.echo(
        f"airports: {len(report.hotels)} hotel(s)  rows {report.rows}  "
        f"no route {report.no_route}  errors {report.errors}"
    )


def print_refresh(out: RefreshSummary, settings: Settings) -> None:
    typer.echo(f"hotels refreshed {len(out.hotels)}  cost ${out.cost_usd:.4f}")
    for h in out.hotels:
        regathered = ", ".join(h.regathered) or "-"
        typer.echo(
            f"  {h.slug:<40} rechecked {h.rechecked}  renewed {h.renewed}  "
            f"regathered {regathered}  system {len(h.system)}  "
            f"{h.decision.value if h.decision else '-'} -> {h.status.value}"
        )
    for slug, error in out.failed.items():
        typer.echo(f"  {slug:<40} failed: {error}", err=True)
    if out.unknown_brands:
        typer.echo(f"unknown brands rejected: {out.unknown_brands} (extend config/brands.yaml)")
    echo_fee_shapes(out.fee_shapes)
    print_aspects(out.aspects, out.aspects_recomputed)
    if out.budget_exhausted:
        typer.echo("stopped at the run budget: queued tasks resume on the next run", err=True)
    url = session_url(str(out.pipeline_run_id), settings.runtime.langfuse_public_base_url)
    typer.echo(f"session: {url or out.pipeline_run_id}")


def print_places_refresh(report: RefreshReport) -> None:
    for d in report.datasets:
        when = "-" if d.newest is None else d.newest.date().isoformat()
        typer.echo(
            f"{d.name:<18} {d.status:<10} snapshots {d.snapshots:<3} {d.bytes / 1e6:>7.1f} MB  "
            f"{when}  {d.detail}"
        )


def print_located(located: locate.Located) -> None:
    """One line per geocoder: a hit, or what the miss says."""
    for r in located.results:
        if isinstance(r, Geocode):
            cached = " (cached)" if r.cached else ""
            typer.echo(
                f"{r.provider:<10} {r.geo.lat:.6f},{r.geo.lng:.6f}  snapshot {r.snapshot_id}"
                f"{cached}  {r.label}"
            )
        else:
            typer.echo(f"{r}")


def print_locate_details(located: locate.Located) -> None:
    """Distance between the geocoders, neighborhood per hit, stations near the first hit."""
    found = locate.hits(located)
    apart = locate.apart_m(located)
    if apart is not None:
        typer.echo(f"distance   {apart:.1f} m")
    for g in found:
        hood = locate.neighborhood_of(g)
        where = (
            f"{hood.nta_name} ({hood.nta_code}) -> {hood.slug or 'not configured'}"
            if hood
            else "outside vendored NTAs"
        )
        typer.echo(f"neighborhood [{g.provider}] {where}")
    for ds, st in locate.stations_near(found[0]):
        typer.echo(
            f"station [{ds}] {st.name}  lines {' '.join(st.lines)}  "
            f"{st.distance_m:.0f} m  ~{st.walk_minutes} min walk (estimated)"
        )
