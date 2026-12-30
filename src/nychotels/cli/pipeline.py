"""Top-level pipeline commands: `run`, `refresh`, `gather`, `verify`, `explain`."""

from __future__ import annotations

import json
import re
from typing import Annotated

import typer
from sqlalchemy import Connection

from nychotels.cli import render
from nychotels.cli.common import require_api_key, require_env, run_async_closing, traced
from nychotels.domain.models import SEED_BATCH_PATTERN, AgentRole
from nychotels.domain.roles import DbRole
from nychotels.harness.tracing import trace_url
from nychotels.obs.explain import explain
from nychotels.obs.explain import render as render_explanation
from nychotels.pipeline import gate, live_check, session, stations
from nychotels.pipeline import refresh as refresh_mod
from nychotels.pipeline.orchestrator import RunOptions
from nychotels.pipeline.roles import (
    ExplorerRunner,
    RunnerContext,
    TaskInput,
    TaskOutcome,
    VerifierRunner,
)
from nychotels.pipeline.system_step import SystemRunner
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.sources.snapshots import SnapshotStore
from nychotels.store.db import make_engine
from nychotels.store.evidence_repo import ClaimRepo, VerificationRepo
from nychotels.store.hotel_repo import HotelRow
from nychotels.store.review_repo import ExplainRepo

_REPLAY_HELP = "Offline: cassette + stored snapshots, rolled back."


def _recorded(
    kind: str, slug: str, replay: bool, work: live_check.Work, report: live_check.Show
) -> None:
    """Run one hotel through `work`, print what happened, exit 1 unless every role succeeded."""
    if not replay:
        require_env()
    settings = load_settings()

    def show(
        conn: Connection,
        store: SnapshotStore,
        hotel: HotelRow,
        results: live_check.Outcomes,
    ) -> None:
        suffix = "  (replay, rolled back)" if replay else ""
        typer.echo(f"hotel {hotel.slug}  {hotel.name}{suffix}")
        for role, out in results:
            render.print_outcome(role, out)
        report(conn, store, hotel, results)

    try:
        if replay:  # before tracing starts, as ever
            live_check.require_recording(kind, slug)
        with traced():
            results = run_async_closing(
                live_check.recorded_run(settings, kind, slug, replay, work, show)
            )
    except live_check.NoRecording as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(code=1) from None
    outcomes = [out for _, out in results]
    typer.echo(f"cost per hotel: ${sum(o.cost_usd for o in outcomes):.4f}")
    for trace_id in dict.fromkeys(o.trace_id for o in outcomes if o.trace_id):
        url = trace_url(trace_id, settings.runtime.langfuse_public_base_url)
        typer.echo(f"trace: {url or trace_id}")
    if not all(o.ok for o in outcomes):
        raise typer.Exit(code=1)


def gather_cmd(
    slug: str,
    replay: Annotated[bool, typer.Option(help=_REPLAY_HELP)] = False,
) -> None:
    """Live: explorer + system step for one hotel; records var/cassettes-live/gather/SLUG.
    --replay reruns from that recording and the stored snapshots, then rolls back."""

    async def work(ctx: RunnerContext, hotel: HotelRow) -> list[tuple[str, TaskOutcome]]:
        explorer = await ExplorerRunner().run(
            TaskInput(hotel_id=hotel.id, agent_role=AgentRole.EXPLORER), ctx
        )
        system = await SystemRunner().run(
            TaskInput(hotel_id=hotel.id, agent_role=AgentRole.SYSTEM), ctx
        )
        return [("explorer", explorer), ("system", system)]

    def report(
        conn: Connection,
        store: SnapshotStore,
        hotel: HotelRow,
        results: live_check.Outcomes,
    ) -> None:
        claims = ClaimRepo(conn, store.text).live_for_hotel(hotel.id)
        typer.echo(f"claims on {hotel.slug} ({len(claims)}):")
        for c in claims:
            typer.echo(f"  {c.attribute:<14} {json.dumps(c.value)}  [{c.author_role}, {c.domain}]")

    _recorded("gather", slug, replay, work, report)


def verify_cmd(
    slug: str,
    replay: Annotated[bool, typer.Option(help=_REPLAY_HELP)] = False,
) -> None:
    """Live: verifier over one hotel's unaccepted explorer claims; records
    var/cassettes-live/verify/SLUG. --replay reruns from that recording, then rolls back."""

    async def work(ctx: RunnerContext, hotel: HotelRow) -> list[tuple[str, TaskOutcome]]:
        task = TaskInput(hotel_id=hotel.id, agent_role=AgentRole.VERIFIER)
        return [("verifier", await VerifierRunner(recheck=True).run(task, ctx))]

    def report(
        conn: Connection,
        store: SnapshotStore,
        hotel: HotelRow,
        results: live_check.Outcomes,
    ) -> None:
        claims = {c.id: c for c in ClaimRepo(conn, store.text).live_for_hotel(hotel.id)}
        for check in VerificationRepo(conn).for_runs(results[0][1].run_ids):
            c = claims[check.claim_id]
            where = f"{check.domain} (tier {check.trust_tier})" if check.domain else "-"
            typer.echo(
                f"  {c.attribute:<14} {json.dumps(c.value)} [{c.domain}]  "
                f"{check.verdict:<12} {where}"
            )

    _recorded("verify", slug, replay, work, report)


def run(
    limit: Annotated[int | None, typer.Option(min=1, help="First N workable hotels.")] = None,
    hotel: Annotated[str | None, typer.Option(help="Only this slug.")] = None,
    queued: Annotated[
        bool, typer.Option("--queued", help="Only hotels with a queued or running task.")
    ] = False,
    replay: Annotated[
        bool, typer.Option(help="Rerun the recorded run offline in a throwaway database.")
    ] = False,
    places_only: Annotated[
        bool,
        typer.Option(
            "--places-only",
            help="Only the free passes on published hotels: places and airport times (no model).",
        ),
    ] = False,
    batch: Annotated[
        str | None,
        typer.Option(
            help="Only this seed batch's hotels; enforces [batches] batch and total spend caps."
        ),
    ] = None,
) -> None:
    """Gather, verify and gate seeded hotels, then summarize published ones. `NYCHOTELS_PROFILE=haiku` for the cheap models."""
    if not replay:
        require_env()
    settings = load_settings()
    if replay and places_only:
        typer.echo("--replay and --places-only do not combine", err=True)
        raise typer.Exit(code=1)
    if batch is not None and not re.fullmatch(SEED_BATCH_PATTERN, batch):
        typer.echo(f"--batch must match {SEED_BATCH_PATTERN}", err=True)
        raise typer.Exit(code=1)
    if replay and (limit is not None or hotel is not None or queued or batch is not None):
        typer.echo(
            "--replay repeats the recorded run: no --limit, --hotel, --queued or --batch", err=True
        )
        raise typer.Exit(code=1)
    if not replay and not places_only:
        require_api_key()
    differences: list[str] = []
    recorded = why = None
    try:
        with traced(log=True):
            if replay:
                again = run_async_closing(session.replay(settings))
                summary, differences = again.summary, again.differences
            else:
                live = run_async_closing(
                    session.run_live(
                        settings,
                        RunOptions(
                            limit=limit,
                            hotel=hotel,
                            queued_only=queued,
                            free_only=places_only,
                            seed_batch=batch,
                        ),
                    )
                )
                summary, recorded, why = live.summary, live.recorded, live.not_recorded
    except session.ReplayError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(code=1) from None
    render.print_summary(summary, settings)
    if replay:
        for line in differences:
            typer.echo(f"differs: {line}", err=True)
        typer.echo(f"replay: {len(differences)} difference(s) from the recorded decisions")
        if differences:
            raise typer.Exit(code=1)
        return
    with make_engine(settings.runtime.db_url(DbRole.OWNER)).connect() as conn:
        reviews = ExplainRepo(conn).open_reviews()
    typer.echo(f"open review items: {len(reviews)}")
    for r in reviews:
        detail = r.detail.get("attribute") or r.detail.get("agent_role") or ""
        typer.echo(f"  {r.hotel_slug:<40} {r.reason.value:<16} {detail}")
    if recorded:
        typer.echo(f"recorded: {recorded} (hotels run --replay)")
    else:
        typer.echo(f"not recorded for replay: {why}")


def refresh_cmd(
    limit: Annotated[int | None, typer.Option(min=1, help="First N hotels due.")] = None,
    hotel: Annotated[str | None, typer.Option(help="Only this slug.")] = None,
    force_expire: Annotated[
        str | None,
        typer.Option(
            "--force-expire",
            hidden=True,
            help="Test only: age these accepted fields (comma-separated) into the window first. "
            "Throwaway databases (*_e2e, *_test) only.",
        ),
    ] = None,
) -> None:
    """Re-check accepted claims of published hotels expiring within [refresh] window_days."""
    settings = load_settings()
    if force_expire is not None:
        attrs = [a.strip() for a in force_expire.split(",") if a.strip()]
        try:
            aged = refresh_mod.force_expire(
                make_engine(settings.runtime.db_url(DbRole.OWNER)), attrs, hotel
            )
        except (refresh_mod.NotThrowawayError, LookupError) as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(code=1) from None
        typer.echo(f"force-expired {aged} accepted claim(s): {', '.join(attrs)}")
    require_api_key()
    try:
        with traced(log=True):
            out = run_async_closing(
                session.refresh_live(settings, refresh_mod.RefreshOptions(limit=limit, hotel=hotel))
            )
    except LookupError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(code=1) from None
    render.print_refresh(out, settings)


def explain_cmd(slug: str, json_: Annotated[bool, typer.Option("--json")] = False) -> None:
    """Explain the latest gate decision for a hotel. Output includes private excerpts."""
    settings = load_settings()
    with make_engine(settings.runtime.db_url(DbRole.OWNER)).connect() as conn:
        try:
            result = explain(
                conn,
                slug,
                settings.runtime.langfuse_public_base_url,
                settings.reviews.window_days,
            )
        except LookupError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(code=1) from None
    typer.echo(result.model_dump_json(indent=2) if json_ else render_explanation(result))


def backfill_stations_cmd() -> None:
    """Give every published hotel its 2nd and 3rd subway station. Free: no model, no network."""
    settings = load_settings()
    deps = gate.GateDeps(
        engine=make_engine(settings.runtime.db_url(DbRole.OWNER)),
        scoring=settings.scoring,
        sources=load_sources(),
        neighborhoods=load_neighborhoods(),
        refresh_window_days=settings.refresh.window_days,
    )
    with traced():
        report = stations.backfill(deps)
    for slug in report.recorded:
        typer.echo(f"{slug}: stations recorded")
    for slug, why in report.left:
        typer.echo(f"{slug}: left unchanged: {why}")
    typer.echo(
        f"recorded {len(report.recorded)}  already current {len(report.skipped)}  "
        f"left unchanged {len(report.left)}"
    )
