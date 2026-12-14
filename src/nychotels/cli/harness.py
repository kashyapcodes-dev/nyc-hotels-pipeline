"""`hotels harness ...`: the toy echo agent that proves the harness end to end."""

from __future__ import annotations

from typing import Annotated

import typer

from nychotels.cli.common import run_async_closing, traced
from nychotels.harness.agent import Failed
from nychotels.harness.smoke import run_smoke
from nychotels.harness.tracing import trace_url
from nychotels.settings import load_settings

app = typer.Typer(no_args_is_help=True, help="Agent harness.")


@app.command("smoke")
def harness_smoke(replay: Annotated[bool, typer.Option()] = False) -> None:
    """Run the toy echo agent (live: records tests/cassettes/smoke; --replay: no network)."""
    settings = load_settings()
    with traced():
        result, log = run_async_closing(run_smoke(settings, replay=replay))
    if isinstance(result, Failed):
        typer.echo(f"failed: {result.kind}: {result.detail}", err=True)
    else:
        typer.echo(f"output: {result.output.model_dump_json()}")
    typer.echo(f"turns: {result.turns}  cost: ${result.cost_usd:.6f}  {result.usage}")
    typer.echo(f"trace_id: {result.trace_id}")
    url = trace_url(result.trace_id, settings.runtime.langfuse_public_base_url)
    if url:
        typer.echo(f"trace: {url}")
    for end in log.finished.values():
        typer.echo(f"agent_run: {end.status} tool_calls={end.tool_calls} {end.output_summary}")
    if isinstance(result, Failed):
        raise typer.Exit(code=1)
