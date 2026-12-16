"""A throwaway Postgres on a random host port for tests and evals: no `make db-up`, no fixed
port, nothing shared with other projects. Needs Docker."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

IMAGE = "postgres:16"  # keep in step with compose.yaml
CONTAINER_VAR = "TEST_PG_CONTAINER"  # the container id, for running pg_dump inside it


@contextmanager
def throwaway_postgres() -> Iterator[None]:
    """Start a container, point DATABASE_URL at it, and remove it on exit."""
    from testcontainers.postgres import PostgresContainer  # a dev dependency

    before = {name: os.environ.get(name) for name in ("DATABASE_URL", CONTAINER_VAR)}
    with PostgresContainer(
        IMAGE, username="hotels", password="hotels", dbname="hotels", driver="psycopg"
    ) as pg:
        os.environ["DATABASE_URL"] = pg.get_connection_url()
        os.environ[CONTAINER_VAR] = str(pg.get_wrapped_container().id)
        try:
            yield
        finally:
            for name, value in before.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
