"""Shared CLI plumbing: tracing scope, async runner that closes resources, credential check."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from typing import Any

import typer

from nychotels import env_check
from nychotels.domain.roles import DbRole
from nychotels.harness.llm_cli import cli_backend_selected
from nychotels.harness.tracing import init_tracing, shutdown_tracing
from nychotels.obs.logging import init_logging
from nychotels.paths import REPO_ROOT
from nychotels.settings import load_settings

LOG_FILE = REPO_ROOT / "var" / "logs" / "pipeline.jsonl"
CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def require_env() -> env_check.EnvReport:
    """Spec 24: refuse (exit 2, before any network call or DB write) a mixed dev/prod setup.
    Called first by every live command; replay commands and `make check` skip it."""
    settings = load_settings()
    try:
        report = env_check.check(settings, os.environ)
    except env_check.EnvConfigError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=2) from None
    if not report.ok:
        typer.echo(report.render(), err=True)
        raise typer.Exit(code=2)
    return report


def database_url() -> str:
    return load_settings().runtime.db_url(DbRole.OWNER)


@contextmanager
def traced(*, log: bool = False) -> Iterator[None]:
    """Tracing on for the block and flushed after it; `log` also writes the pipeline log file."""
    init_tracing("nychotels", env=env_check.current_env(load_settings(), os.environ))
    if log:
        init_logging(LOG_FILE)
    try:
        yield
    finally:
        shutdown_tracing()


def run_async_closing[T](
    work: Coroutine[Any, Any, T], *closers: Callable[[], Awaitable[object]]
) -> T:
    """`asyncio.run(work)`, then every closer (a fetcher's `aclose`, a client's `close`), even on error."""

    async def go() -> T:
        try:
            return await work
        finally:
            for close in closers:
                await close()

    return asyncio.run(go())


def _has_api_key() -> bool:
    return cli_backend_selected() or any(os.environ.get(k) for k in CREDENTIAL_VARS)


def require_api_key() -> None:
    """Without a key every task would fail the same way and every hotel would escalate."""
    if not _has_api_key():
        typer.echo("no ANTHROPIC_API_KEY in the environment: nothing was run", err=True)
        raise typer.Exit(code=1)
