"""`hotels eval ...`: eval suites and model comparison, mounted by `nychotels.cli` as a sub-app.

Lives in the repo-root `evals/` package (outside `src/`), so the `nychotels.cli` helpers are
imported inside the commands: importing this module alone never pulls in the CLI package.
"""

from __future__ import annotations

from typing import Annotated

import typer

app = typer.Typer(no_args_is_help=True, help="Evals.")


@app.command("run")
def eval_run(
    suite: Annotated[str | None, typer.Option(help="One suite; default all.")] = None,
    live: Annotated[bool, typer.Option(help="Call the API (costs money; 3 trials).")] = False,
    trials: Annotated[int | None, typer.Option(min=1, help="Trials per case (live only).")] = None,
    record: Annotated[
        bool, typer.Option(help="Call the API once and re-record cassettes.")
    ] = False,
) -> None:
    """Run eval suites: replay from cassettes by default (free, no key)."""
    from evals import runner
    from evals.postgres import throwaway_postgres
    from evals.spend import policy_for
    from evals.suites import suites
    from nychotels.cli.common import require_api_key, require_env, traced

    policy = policy_for(suite)

    if suite is not None and suite not in suites():
        typer.echo(f"unknown suite {suite!r}; known: {', '.join(suites())}", err=True)
        raise typer.Exit(code=1)
    if live and record:
        typer.echo("--live and --record are separate runs", err=True)
        raise typer.Exit(code=1)
    if trials is not None and not live:
        typer.echo("--trials needs --live (replay and record run each case once)", err=True)
        raise typer.Exit(code=1)
    mode = runner.Mode.RECORD if record else runner.Mode.LIVE if live else runner.Mode.REPLAY
    if mode is not runner.Mode.REPLAY:
        require_env()
        require_api_key()
        ledger = policy.ledger()
        typer.echo(f"live spend so far: ${ledger.total():.2f} of ${ledger.cap_usd:.2f}")
    with traced(), throwaway_postgres():
        report = runner.run(
            runner.EvalOptions(
                suites=(suite,) if suite else None,
                mode=mode,
                trials=trials,
                label=mode.value,
                ledger=policy.ledger(),
            )
        )
    typer.echo(runner.render(report))
    # a one-suite replay is not the whole picture; live and record runs always leave a summary
    if suite is None or mode is not runner.Mode.REPLAY:
        typer.echo(f"summary: {runner.write_summary(report)}")
    if report.aborted:
        raise typer.Exit(code=3)
    if not report.ok:
        raise typer.Exit(code=1)


@app.command("compare")
def eval_compare(
    role: Annotated[str, typer.Option(help="Model role, e.g. verifier_extract.")],
    models: Annotated[str, typer.Option(help="Comma-separated model ids.")],
    trials: Annotated[int, typer.Option(min=1)] = 1,
) -> None:
    """Run a role's suites live once per model (verifier_planted_false; role chat: chat_retrieval and
    chat_guardrails); report pass rate, cost, latency per suite."""
    from evals import compare as compare_mod
    from nychotels.cli.common import require_api_key, require_env, traced
    from nychotels.settings import ModelRole

    require_env()
    if role not in {r.value for r in ModelRole}:
        typer.echo(
            f"unknown role {role!r}; known: {', '.join(r.value for r in ModelRole)}", err=True
        )
        raise typer.Exit(code=1)
    require_api_key()
    names = [m.strip() for m in models.split(",") if m.strip()]
    if len(names) < 2:
        typer.echo("--models needs at least two model ids", err=True)
        raise typer.Exit(code=1)
    with traced():
        result = compare_mod.compare(role, names, trials=trials)
    typer.echo(compare_mod.render(result))
    typer.echo(f"saved: {compare_mod.save(result)}")
    if result.aborted:
        raise typer.Exit(code=3)
