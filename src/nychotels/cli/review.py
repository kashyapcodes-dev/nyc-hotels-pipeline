"""`hotels review ...`: serve the review UI, backfill facts from past reviewer notes, accept a
left-out subway station."""

from __future__ import annotations

from typing import Annotated

import typer

from nychotels.cli.common import run_async_closing, traced
from nychotels.harness.llm_cli import make_llm
from nychotels.pipeline.note_backfill import backfill_notes
from nychotels.pipeline.review import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    ReviewDeps,
    ReviewError,
    ServeRefused,
    accept_station,
    check_serve,
)
from nychotels.settings import load_env_file, load_settings

REVIEW_APP = "nychotels.review_ui.app:from_settings"

app = typer.Typer(no_args_is_help=True, help="Review queue UI.")


@app.command("serve")
def review_serve(
    host: Annotated[str, typer.Option(help="Loopback only.")] = DEFAULT_HOST,
    port: Annotated[int, typer.Option()] = DEFAULT_PORT,
) -> None:
    """Serve the review UI on 127.0.0.1:8001. Needs REVIEWER_ID; refuses non-loopback hosts."""
    settings = load_settings()
    try:
        check_serve(host, settings.runtime.reviewer_id)
    except ServeRefused as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(code=1) from None
    import uvicorn  # the server is only needed here

    typer.echo(f"review UI: http://{host}:{port}  (reviewer {settings.runtime.reviewer_id})")
    typer.echo("requeued work runs on the next `hotels run`; the UI never runs agents")
    # by import string: cli and review_ui are peer layers (architecture §3)
    uvicorn.run(REVIEW_APP, factory=True, host=host, port=port, log_level="warning")


@app.command("backfill-notes")
def review_backfill_notes() -> None:
    """LIVE: read past reviewer notes and record the facts they state (e.g. official_url)."""
    load_env_file()
    settings = load_settings()
    with traced():
        llm = make_llm(settings)
        deps = ReviewDeps.from_settings(
            settings, str(settings.runtime.reviewer_id or "backfill"), llm
        )
        out = run_async_closing(backfill_notes(deps), llm.close)
    typer.echo(
        f"notes read {out.notes_read}  with facts {out.notes_with_facts}  "
        f"hotels regated {out.hotels_regated}"
    )


@app.command("accept-station")
def review_accept_station(
    slug: Annotated[str, typer.Argument(help="A published hotel.")],
    rank: Annotated[int, typer.Option(help="2 or 3: the station's position by distance.")],
    reason: Annotated[str, typer.Option(help="Reason tag, as in the review UI.")],
    note: Annotated[str, typer.Option()] = "",
) -> None:
    """Accept a left-out 2nd or 3rd subway station. Needs REVIEWER_ID."""
    settings = load_settings()
    reviewer = (settings.runtime.reviewer_id or "").strip()
    if not reviewer:
        typer.echo("REVIEWER_ID is not set: resolutions must name a reviewer", err=True)
        raise typer.Exit(code=1)
    deps = ReviewDeps.from_settings(settings, reviewer, None)
    try:
        out = run_async_closing(accept_station(deps, slug, rank, reason, note))
    except ReviewError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(code=1) from None
    typer.echo(out.message)
