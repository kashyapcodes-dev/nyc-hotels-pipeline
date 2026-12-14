"""`hotels db ...`: schema, backup, restore, login roles."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy import Engine

from nychotels import db_roles, env_check
from nychotels.audit import backup
from nychotels.cli.common import database_url, require_env
from nychotels.domain.roles import DbRole
from nychotels.settings import MissingConfig, load_settings
from nychotels.store.db import init_db, make_engine

Transport = Annotated[
    backup.TransportName,
    typer.Option(
        "--transport",
        envvar="NYCHOTELS_BACKUP_TRANSPORT",
        help="docker: pg tools in the compose db container (default). direct: local pg tools on the URL.",
    ),
]

app = typer.Typer(no_args_is_help=True, help="Database.")


@app.command("init")
def db_init() -> None:
    """Apply db/schema.sql and pending db/migrations, then load config/brands.yaml. Safe to re-run."""
    applied = init_db(make_engine(database_url()))
    typer.echo(f"applied: {', '.join(applied)}" if applied else "up to date")


@app.command("backup")
def db_backup(transport: Transport = backup.TransportName.DOCKER) -> None:
    """pg_dump (compose db container, or --transport direct) + tar of var/snapshots, one timestamp."""
    try:
        result = backup.backup(database_url(), transport=backup.TRANSPORTS[transport]())
    except backup.BackupError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(code=1) from None
    for name, size in result.sizes().items():
        typer.echo(f"{result.dump.parent / name}  {size} bytes")


@app.command("restore")
def db_restore(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="A .dump file.")],
    yes: Annotated[bool, typer.Option("--yes", help="Required: restore overwrites.")] = False,
    transport: Transport = backup.TransportName.DOCKER,
) -> None:
    """Replace the database and var/snapshots with a backup's (the matching .snapshots.tar).
    Onto Neon: direct transport, `--no-owner --no-acl`, no snapshots, then `db init` and
    `db roles` (their password env vars must be set; checked before anything is overwritten)."""
    report = require_env()
    if not yes:
        typer.echo("restore replaces the database and var/snapshots: pass --yes", err=True)
        raise typer.Exit(code=1)
    neon = report.db_classes.get(DbRole.OWNER.value) is env_check.HostClass.NEON
    plan = backup.plan_restore(neon=neon)
    if plan.then and (absent := db_roles.missing_passwords(os.environ)):
        typer.echo(
            f"missing password env var(s): {', '.join(absent)}: nothing was restored", err=True
        )
        raise typer.Exit(code=2)
    chosen = backup.TransportName.DIRECT if neon else transport  # a docker exec cannot reach Neon
    try:
        backup.restore(database_url(), file, transport=backup.TRANSPORTS[chosen](), plan=plan)
    except backup.BackupError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"restored {file.name}")
    if plan.then:
        db_init()
        roles(verify=False)


@app.command("roles")
def roles(
    verify: Annotated[
        bool, typer.Option("--verify", help="Check the grants as site_reader and chat_api.")
    ] = False,
) -> None:
    """Create the login roles pipeline_owner, site_reader, chat_api (passwords from
    PIPELINE_OWNER_PASSWORD, SITE_READER_PASSWORD, CHAT_API_PASSWORD); idempotent. Use the owner
    connection. With --verify, test the grants instead."""
    url = database_url()
    owner = make_engine(url)
    try:
        if verify:
            _verify(owner, url)
            return
        try:
            results = db_roles.ensure_logins(owner, os.environ)
        except db_roles.MissingPasswords as e:
            typer.echo(f"{e}: nothing was created", err=True)
            raise typer.Exit(code=2) from None
        except db_roles.MissingParent as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(code=1) from None
        for r in results:
            typer.echo(f"{r.login}: {r.outcome.value}")
        typer.echo("connection strings (replace <password>):")
        for name, template in db_roles.url_templates(url).items():
            typer.echo(f"  {name}: {template}")
    finally:
        owner.dispose()


def _verify(owner: Engine, owner_url: str) -> None:
    """Connect as site_reader and chat_api (their env URLs, else the owner URL with the
    password env var) and exit 1 listing every grant that is not as specified."""
    settings = load_settings()
    engines: list[Engine] = []
    for role, login in ((DbRole.WEB, db_roles.WEB), (DbRole.CHAT, db_roles.CHAT)):
        try:
            engines.append(make_engine(settings.runtime.db_url(role)))
            continue
        except MissingConfig:
            pass
        var = next(x.password_var for x in db_roles.LOGINS if x.name == login)
        if not os.environ.get(var):
            typer.echo(f"neither the {login} URL nor {var} is set", err=True)
            raise typer.Exit(code=2)
        engines.append(
            make_engine(
                db_roles.login_url(owner_url, login, os.environ[var]).render_as_string(
                    hide_password=False
                )
            )
        )
    try:
        findings = db_roles.verify_grants(owner, engines[0], engines[1])
    finally:
        for e in engines:
            e.dispose()
    for f in findings:
        typer.echo(str(f), err=True)
    if findings:
        raise typer.Exit(code=1)
    typer.echo("grants ok: site_reader and chat_api")
