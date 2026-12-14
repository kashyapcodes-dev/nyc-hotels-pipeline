"""`hotels airports ...` and the non-blocking airports step at the end of `hotels run` (spec 16)."""

from __future__ import annotations

from typing import Annotated

import typer

from nychotels.cli import render
from nychotels.domain.roles import DbRole
from nychotels.pipeline import airports as airports_mod
from nychotels.settings import load_routing, load_settings
from nychotels.store.db import make_engine

app = typer.Typer(no_args_is_help=True, help="Airport access times (spec 16).")


@app.command("compute")
def airports_compute(
    hotel: Annotated[str | None, typer.Option(help="Only this slug.")] = None,
    stale: Annotated[
        bool, typer.Option("--stale", help="Only hotels whose rows are stale.")
    ] = False,
) -> None:
    """Estimated airport times (OTP transit, OSRM car) for published hotels. Needs the engines."""
    settings = load_settings()
    cfg = load_routing()
    engine = make_engine(settings.runtime.db_url(DbRole.OWNER))
    try:
        report = airports_mod.compute(
            engine,
            airports_mod.default_engines(settings.routing, cfg),
            cfg,
            slug=hotel,
            only_stale=stale,
        )
    except (airports_mod.EnginesNotUp, LookupError, FileNotFoundError) as e:
        typer.echo(
            str(e.args[0] if isinstance(e, LookupError | FileNotFoundError) else e), err=True
        )
        raise typer.Exit(code=1) from None
    finally:
        engine.dispose()
    render.print_airports(report)
    if report.errors:
        raise typer.Exit(code=1)
