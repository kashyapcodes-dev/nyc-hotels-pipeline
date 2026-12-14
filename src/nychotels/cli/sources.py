"""`hotels sources ...`: polite fetch, open-data refresh, geocoding probe."""

from __future__ import annotations

from typing import Annotated, Literal

import typer

from nychotels.cli import render
from nychotels.cli.common import run_async_closing, traced
from nychotels.domain.roles import DbRole
from nychotels.pipeline.composition import fetch_only
from nychotels.settings import load_places, load_settings
from nychotels.sources import locate
from nychotels.sources.fetcher import FetchRefused
from nychotels.sources.places import refresh_places
from nychotels.sources.snapshots import Snapshot
from nychotels.store.db import make_engine

app = typer.Typer(no_args_is_help=True, help="Fetching and open data.")


@app.command("fetch")
def sources_fetch(url: str) -> None:
    """Fetch a URL through the polite fetcher; prints snapshot id and tier."""
    settings = load_settings()
    with traced(), make_engine(settings.runtime.db_url(DbRole.OWNER)).begin() as conn:
        fetcher = fetch_only(settings, conn)
        result = run_async_closing(fetcher.fetch(url), fetcher.aclose)
    if not isinstance(result, Snapshot):
        kind = "refused" if isinstance(result, FetchRefused) else "failed"
        typer.echo(f"{kind}: {result}", err=True)
        raise typer.Exit(code=1)
    status = "cached" if result.cached else "fetched"
    typer.echo(
        f"snapshot {result.id}  tier {result.trust_tier}  {result.source_type}  "
        f"domain {result.domain}  {status}"
    )
    if result.injection_signals:
        typer.echo(f"injection signals (recorded only): {', '.join(result.injection_signals)}")


@app.command("refresh-places")
def sources_refresh_places(
    only: Annotated[
        Literal["dohmh", "osm"] | None,
        typer.Option(help="dohmh (DOHMH and NYS retail food stores) or osm (Overpass, Wikidata)."),
    ] = None,
    force: Annotated[
        bool, typer.Option(help="Download even when a recent snapshot exists.")
    ] = False,
) -> None:
    """Download the open-data extracts behind local places (spec 15) as snapshots under var/."""
    settings = load_settings()
    engine = make_engine(settings.runtime.db_url(DbRole.OWNER))
    try:
        with traced(), engine.connect() as raw:
            conn = raw.execution_options(isolation_level="AUTOCOMMIT")
            fetcher = fetch_only(settings, conn)
            report = run_async_closing(
                refresh_places(
                    fetcher,
                    load_places(),
                    settings.places,
                    only=only,
                    force=force,
                ),
                fetcher.aclose,
            )
    finally:
        engine.dispose()
    render.print_places_refresh(report)
    if report.failed:
        raise typer.Exit(code=1)


@app.command("locate")
def sources_locate(address: str) -> None:
    """Geocode an address with both geocoders; print distance, neighborhood, nearest stations."""
    settings = load_settings()
    with traced(), make_engine(settings.runtime.db_url(DbRole.OWNER)).begin() as conn:
        fetcher = fetch_only(settings, conn)
        located = run_async_closing(locate.geocode_both(fetcher, address), fetcher.aclose)
    render.print_located(located)
    if not locate.hits(located):
        raise typer.Exit(code=1)
    render.print_locate_details(located)
