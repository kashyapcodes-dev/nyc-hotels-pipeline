"""`hotels env check` (spec 24): print the DB, Langfuse and profile classes; exit 2 on a mixed setup."""

from __future__ import annotations

import typer

from nychotels.cli.common import require_env

app = typer.Typer(no_args_is_help=True, help="Environment guard.")


@app.command("check")
def env_check_cmd() -> None:
    """Classify DATABASE_URL* and LANGFUSE_BASE_URL (local, neon, cloud, none, unknown). Exit 2
    when dev and prod are mixed or a host is unknown. Hosts only: never a user, password or query."""
    typer.echo(require_env().render())
