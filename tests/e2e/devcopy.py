"""Throwaway copies of databases for the live e2e scenarios.

`CREATE DATABASE <copy> TEMPLATE <source>` needs no other session on the source, so a busy source
is reported with who holds it. Helper copies of the development database must be named
`*_live_e2e`: replay scenarios and unit tests recreate their own databases with
`DROP ... WITH (FORCE)`, and a shared name would let a parallel test run kill a live run.
Postgres may be restarting when a scenario starts, so copying waits for it first.
"""

from __future__ import annotations

import time

import psycopg
from conftest import db_url_for_tests
from sqlalchemy import URL, Connection, Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError

LIVE_SUFFIX = "_live_e2e"
READY_TIMEOUT_S = 60.0
NOT_READY = (
    "the database system is",
    "Connection refused",
    "could not receive data",
    "server closed the connection unexpectedly",  # a Docker published port, server still booting
)


class DevCopyError(RuntimeError):
    """A database could not be copied; the message says why (and who holds the source)."""


def wait_until_ready(admin: Engine, timeout_s: float = READY_TIMEOUT_S) -> None:
    """Return once Postgres accepts connections. A server that is starting up, recovering or
    refusing connections is retried for `timeout_s`; any other error is raised at once."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            with admin.connect() as c:
                c.execute(text("SELECT 1"))
            return
        except OperationalError as e:
            # First line only: with several addresses, later lines list every attempt, and the
            # `::1` attempt is refused even when the server is up.
            first = str(e.orig).splitlines()[0]
            if not any(s in first for s in NOT_READY) or time.monotonic() > deadline:
                raise
            time.sleep(1.0)


def copy_database(admin: Engine, source: str, target: str) -> None:
    """Replace database `target` with a copy of `source`, through `admin` (autocommit, on
    neither of them). Raises `DevCopyError` when the copy cannot be made."""
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{target}" WITH (FORCE)'))
        try:
            c.execute(text(f'CREATE DATABASE "{target}" TEMPLATE "{source}"'))
        except DBAPIError as e:
            raise DevCopyError(f"cannot copy {source}: {_why(c, e, source)}") from e


def copy_dev_database(suffix: str) -> URL:
    """Replace `<dev db><suffix>` with a copy of the dev database and return its URL. A suffix
    not ending in `_live_e2e` is refused before any database is touched."""
    if not suffix.endswith(LIVE_SUFFIX):
        raise ValueError(f"live copy suffix must end in {LIVE_SUFFIX!r}, got {suffix!r}")
    dev = db_url_for_tests("")
    copy = db_url_for_tests(suffix)
    assert dev.database and copy.database
    admin = create_engine(dev.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        wait_until_ready(admin)
        copy_database(admin, dev.database, copy.database)
    finally:
        admin.dispose()
    return copy


def _why(c: Connection, e: DBAPIError, source: str) -> str:
    if not isinstance(e.orig, psycopg.errors.ObjectInUse):
        return str(e.orig).splitlines()[0]
    holders = c.execute(
        text(
            "SELECT pid, coalesce(nullif(application_name, ''), '?'), state FROM pg_stat_activity"
            " WHERE datname = :d AND pid <> pg_backend_pid()"
        ),
        {"d": source},
    ).all()
    who = ", ".join(f"pid {p} ({app}, {state})" for p, app, state in holders) or "none listed"
    return f"other sessions on it: {who}"
