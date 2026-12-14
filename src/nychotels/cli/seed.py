"""`hotels seed ...`: seed hotels from YAML, Kaggle conversion."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

import typer
import yaml
from pydantic import TypeAdapter

from nychotels.cli.common import database_url, run_async_closing, traced
from nychotels.domain.models import SEED_BATCH_PATTERN, SeedHotel
from nychotels.domain.roles import DbRole
from nychotels.paths import REPO_ROOT
from nychotels.pipeline.composition import fetch_only
from nychotels.settings import load_neighborhoods, load_settings
from nychotels.sources import kaggle
from nychotels.sources.neighborhoods import seed_neighborhoods
from nychotels.store.db import make_engine
from nychotels.store.hotel_repo import HotelRepo

KAGGLE_OUT = Path("data/seed/kaggle")
KAGGLE_REPORT = REPO_ROOT / "var" / "seed" / "kaggle-report.json"

app = typer.Typer(no_args_is_help=True, help="Seed data.")


@app.command("load")
def seed_load(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    batch: Annotated[
        str, typer.Option(help="Tag for core.hotels.seed_batch, e.g. b1 or seed20 ([a-z0-9-]+).")
    ],
) -> None:
    """Upsert config/neighborhoods.yaml, then insert seed hotels as `discovered` tagged with
    --batch. Existing hotels (same dedupe key) are skipped, never modified. Runs no pipeline."""
    if not re.fullmatch(SEED_BATCH_PATTERN, batch):
        typer.echo(f"--batch must match {SEED_BATCH_PATTERN}", err=True)
        raise typer.Exit(code=2)
    seeds = TypeAdapter(list[SeedHotel]).validate_python(yaml.safe_load(file.read_text()))
    with make_engine(database_url()).begin() as conn:
        hoods = seed_neighborhoods(conn)
        refs = [HotelRepo(conn).add_seeded(s, batch) for s in seeds]
    created = sum(r.created for r in refs)
    typer.echo(f"neighborhoods: {', '.join(hoods)}")
    typer.echo(f"seed {batch}: {created} inserted, {len(refs) - created} already present")


@app.command("convert-kaggle")
def seed_convert_kaggle(
    csv_file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, metavar="CSV")],
    batch_size: Annotated[int, typer.Option(min=1)] = kaggle.DEFAULT_BATCH_SIZE,
    out: Annotated[Path, typer.Option()] = KAGGLE_OUT,
) -> None:
    """Kaggle CSV -> seed batch YAMLs (name + GeoSearch address). Reads only name and
    coordinates; drops rows outside active neighborhoods and duplicates. Network: GeoSearch."""
    settings = load_settings()
    with traced(), make_engine(settings.runtime.db_url(DbRole.OWNER)).begin() as conn:
        fetcher = fetch_only(settings, conn)
        hotels = HotelRepo(conn).identities()
        batches, report = run_async_closing(
            kaggle.convert(csv_file, hotels, load_neighborhoods(), fetcher, batch_size),
            fetcher.aclose,
        )
    paths = kaggle.write_batches(batches, out)
    KAGGLE_REPORT.parent.mkdir(parents=True, exist_ok=True)
    KAGGLE_REPORT.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    typer.echo(f"rows {report.total_rows}  kept {report.kept}")
    for reason, n in report.dropped.items():
        typer.echo(f"  dropped {reason.value:<30} {n}")
    for path in paths:
        typer.echo(f"{path}  {len(report.batches[path.name])} hotels")
    typer.echo(f"report: {KAGGLE_REPORT}")
