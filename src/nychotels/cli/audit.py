"""`hotels audit ...`: audit trail reports and backfill."""

from __future__ import annotations

from typing import Annotated

import typer

from nychotels.audit import backfill, report
from nychotels.cli.common import database_url
from nychotels.store.db import make_engine

app = typer.Typer(no_args_is_help=True, help="Audit trail and learning data.")


@app.command("report")
def audit_report(
    batch: Annotated[str | None, typer.Option(help="Only this seed batch's KPI row.")] = None,
    json_: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Batch KPIs, field interventions and domain corrections (the `ops` views)."""
    data = report.collect(make_engine(database_url()), batch)
    typer.echo(report.to_json(data) if json_ else report.to_markdown(data))


@app.command("backfill")
def audit_backfill() -> None:
    """Best-effort audit history for existing claims and closed review items. Idempotent."""
    out = backfill.backfill(make_engine(database_url()))
    typer.echo(f"claim events added: {out.claim_events}; review events added: {out.review_events}")
