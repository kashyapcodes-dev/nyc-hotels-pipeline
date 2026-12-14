"""`hotels retro ...` (spec 22): the learning loop. `run` turns a batch's structured history into
open findings; `accept` / `dismiss` record the owner's decision (accepting applies nothing: the
change is the owner's own commit)."""

from __future__ import annotations

from typing import Annotated

import typer

from nychotels.cli.common import database_url, require_api_key, run_async_closing, traced
from nychotels.harness.llm_cli import make_llm
from nychotels.harness.tracing import trace_url
from nychotels.retro import repo
from nychotels.retro import run as retro_run
from nychotels.retro import signals as sig
from nychotels.retro.models import Status, StoredFinding
from nychotels.retro.repo import RetroError
from nychotels.settings import MissingConfig, RetroSettings, load_settings
from nychotels.store.db import make_engine

app = typer.Typer(no_args_is_help=True, help="Retro agent: findings between batches.")


def _line(f: StoredFinding) -> str:
    return f"{str(f.id)[:8]}  {f.batch}  {f.category.value}  {f.status.value}  {f.title}"


def _refuse(exc: RetroError) -> typer.Exit:
    typer.echo(str(exc), err=True)
    return typer.Exit(code=1)


@app.command("run")
def run_cmd(
    batch: Annotated[str, typer.Option(help="Seed batch to review.")],
    force: Annotated[bool, typer.Option(help="Replace this batch's open findings.")] = False,
) -> None:
    """Compute signals, ask the retro model for findings, store them, write var/retro/BATCH.md."""
    settings = load_settings()
    try:
        cfg = settings.section("retro", RetroSettings)
    except MissingConfig as exc:
        typer.echo(f"{exc} (add a [retro] section to config/settings.toml)", err=True)
        raise typer.Exit(code=2) from exc
    engine = make_engine(database_url())
    evals = sig.load_eval_results()

    with engine.connect() as c:
        if repo.count(c, batch) and not force:
            raise _refuse(RetroError(f"findings already exist for batch {batch}; use --force"))
        if sig.compute(c, batch, cfg, evals):  # a key is needed only to ask the model
            require_api_key()
    llm = make_llm(settings)
    with traced():
        try:
            result = run_async_closing(
                retro_run.run(
                    engine,
                    llm,
                    batch,
                    cfg,
                    untrusted_max_chars=settings.harness.untrusted_max_chars,
                    evals=evals,
                    force=force,
                ),
                llm.close,
            )
        except RetroError as exc:
            raise _refuse(exc) from exc
    if result.failure:
        typer.echo(f"retro failed: {result.failure}", err=True)
        raise typer.Exit(code=1)
    rejected = ", ".join(f"{k}: {v}" for k, v in sorted(result.rejected.items())) or "none"
    typer.echo(
        f"signals: {len(result.signals)}; findings: {len(result.findings)}; rejected: {rejected}"
    )
    typer.echo(f"cost: ${result.cost_usd:.4f}")
    if result.trace_id:
        url = trace_url(result.trace_id, settings.runtime.langfuse_public_base_url)
        typer.echo(f"trace: {url or result.trace_id}")
    typer.echo(f"report: {result.report_path}")


@app.command("list")
def list_cmd(
    batch: Annotated[str | None, typer.Option()] = None,
    status: Annotated[Status | None, typer.Option(help="open | accepted | dismissed")] = None,
) -> None:
    """Findings: id (short), batch, category, status, title."""
    with make_engine(database_url()).connect() as c:
        rows = repo.list_findings(c, batch, status)
    for f in rows:
        typer.echo(_line(f))
    if not rows:
        typer.echo("no findings")


@app.command("accept")
def accept_cmd(
    id_: Annotated[str, typer.Argument(metavar="ID", help="Unique id prefix, 8+ characters.")],
    commit: Annotated[str | None, typer.Option(help="The owner's commit that applied it.")] = None,
) -> None:
    """Record that you accept a finding (it applies nothing); --commit stores the change's SHA."""
    try:
        with make_engine(database_url()).begin() as c:
            f = repo.accept(c, id_, commit)
    except RetroError as exc:
        raise _refuse(exc) from exc
    typer.echo(_line(f) + (f"  commit {f.applied_commit}" if f.applied_commit else ""))


@app.command("dismiss")
def dismiss_cmd(
    id_: Annotated[str, typer.Argument(metavar="ID", help="Unique id prefix, 8+ characters.")],
    note: Annotated[str, typer.Option(help="Why (required).")],
) -> None:
    """Dismiss a finding with a reason."""
    try:
        with make_engine(database_url()).begin() as c:
            f = repo.dismiss(c, id_, note)
    except RetroError as exc:
        raise _refuse(exc) from exc
    typer.echo(_line(f))
