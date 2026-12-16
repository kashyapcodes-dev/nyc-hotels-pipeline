"""Shared fixtures. DB tests run against a throwaway database (default: `<DATABASE_URL db>_test`,
in a Postgres container started for the run; TEST_DATABASE_URL points at another server instead) that is recreated once per session; each test runs in a
transaction that is rolled back.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import URL, Connection, Engine, create_engine, make_url, text

from evals.postgres import throwaway_postgres
from nychotels.domain.roles import DbRole
from nychotels.harness.tracing import init_tracing
from nychotels.settings import ENV_FILE_VAR, load_settings
from nychotels.store.db import init_db, make_engine

pytest_plugins = [
    "e2e.plugin",
    "airports_world",
]  # end-to-end scenarios: spend cap, report (spec 11)

os.environ[ENV_FILE_VAR] = ""  # tests never read the developer's dotenv file
# Plain help output: CI otherwise forces colour codes that split option names.
os.environ["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"

_POSTGRES = throwaway_postgres()


def pytest_configure() -> None:
    if not os.environ.get("TEST_DATABASE_URL"):
        _POSTGRES.__enter__()


def pytest_unconfigure() -> None:
    if os.environ.get("TEST_PG_CONTAINER"):
        _POSTGRES.__exit__(None, None, None)


def db_url_for_tests(suffix: str = "_test") -> URL:
    raw = os.environ.get("TEST_DATABASE_URL")
    if raw:
        url = make_url(raw)
        return url if suffix == "_test" else url.set(database=f"{url.database}{suffix}")
    base = make_url(load_settings().runtime.db_url(DbRole.OWNER))
    return base.set(database=f"{base.database}{suffix}")


def recreate_database(url: URL) -> Engine:
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
        c.execute(text(f'CREATE DATABASE "{url.database}"'))
    admin.dispose()
    return make_engine(url.render_as_string(hide_password=False))


_SPANS = InMemorySpanExporter()


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    """Finished spans of this test (the process-wide provider exports to memory in tests)."""
    init_tracing("nychotels-tests", exporter=_SPANS)
    _SPANS.clear()
    yield _SPANS
    _SPANS.clear()


def flushed(exporter: InMemorySpanExporter) -> list[ReadableSpan]:
    init_tracing("nychotels-tests", exporter=_SPANS).force_flush()
    return list(exporter.get_finished_spans())


@pytest.fixture(scope="session")
def engine() -> Iterator[Engine]:
    eng = recreate_database(db_url_for_tests())
    init_db(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def db(engine: Engine) -> Iterator[Connection]:
    with engine.connect() as conn:
        tx = conn.begin()
        yield conn
        tx.rollback()
