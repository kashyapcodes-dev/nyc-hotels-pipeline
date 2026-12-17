"""The live e2e dev-database copy: name guard, copy, a clear error when the source is busy,
waiting out a Postgres that is not accepting connections yet, and its use by `scenario_db`.
A small stand-in database plays the dev database throughout."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

import pytest
from conftest import db_url_for_tests, recreate_database
from e2e import recording
from e2e.devcopy import DevCopyError, copy_dev_database, wait_until_ready
from sqlalchemy import URL, Engine, create_engine, make_url, text
from sqlalchemy.exc import OperationalError

SUFFIX = "_t_live_e2e"


def _run(url: URL, sql: str) -> list[object]:
    engine = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with engine.connect() as c:
            result = c.execute(text(sql))
            return list(result.scalars()) if result.returns_rows else []
    finally:
        engine.dispose()


def _databases(url: URL) -> list[object]:
    return _run(url.set(database="postgres"), "SELECT datname FROM pg_database ORDER BY 1")


@pytest.fixture
def source(monkeypatch: pytest.MonkeyPatch) -> Iterator[URL]:
    """A database standing in for the dev database (`db_url_for_tests("")`), one marker row."""
    url = db_url_for_tests("_devcopy_src")
    recreate_database(url).dispose()
    _run(url, "CREATE TABLE marker AS SELECT 1 AS id")
    with monkeypatch.context() as m:
        m.setenv("TEST_DATABASE_URL", url.render_as_string(hide_password=False))
        yield url


@contextmanager
def _holding(url: URL) -> Iterator[int]:
    """Another session on `url`'s database; yields its pid."""
    engine = create_engine(url, connect_args={"application_name": "holder-app"})
    try:
        with engine.connect() as c:
            yield c.execute(text("SELECT pg_backend_pid()")).scalar_one()
    finally:
        engine.dispose()


def test_ac5_a_name_that_is_not_a_live_name_touches_no_database(source: URL) -> None:
    other = source.set(database=f"{source.database}_fields_e2e")  # a replay scenario's name
    recreate_database(other).dispose()
    _run(other, "CREATE TABLE keep (id int)")
    before = _databases(source)
    with pytest.raises(ValueError, match="_live_e2e"):
        copy_dev_database("_fields_e2e")
    with pytest.raises(ValueError, match="_live_e2e"):
        copy_dev_database("_never_e2e")
    assert _databases(source) == before
    assert _run(other, "SELECT count(*) FROM keep") == [0]


def test_ac6_the_copy_holds_the_source_data_and_replaces_an_earlier_copy(source: URL) -> None:
    first = copy_dev_database(SUFFIX)
    assert _run(first, "SELECT id FROM marker") == [1]
    _run(first, "CREATE TABLE stale (id int)")
    copy = copy_dev_database(SUFFIX)
    assert _run(copy, "SELECT to_regclass('stale') IS NULL") == [True]


def test_ac6_a_busy_source_names_the_sessions_holding_it(source: URL) -> None:
    with _holding(source) as pid, pytest.raises(DevCopyError) as caught:
        copy_dev_database(SUFFIX)
    message = str(caught.value)
    assert f"cannot copy {source.database}:" in message
    assert f"pid {pid} (holder-app, idle in transaction)" in message


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_ac7_refused_connections_are_retried_until_the_timeout(host: str) -> None:
    nowhere = create_engine(make_url(db_url_for_tests()).set(host=host, port=1))
    started = time.monotonic()
    with pytest.raises(OperationalError, match="refused"):
        wait_until_ready(nowhere, timeout_s=1.5)
    assert time.monotonic() - started >= 1.0
    nowhere.dispose()


@pytest.mark.parametrize(
    "state", ["is starting up", "is in recovery mode", "is not yet accepting connections"]
)
def test_ac7_a_postgres_that_is_not_ready_is_waited_for(
    state: str, monkeypatch: pytest.MonkeyPatch, engine: Engine
) -> None:
    connect = engine.connect
    refusals = [OperationalError("", None, Exception(f"FATAL:  the database system {state}"))]

    def flaky() -> object:
        if refusals:
            raise refusals.pop()
        return connect()

    monkeypatch.setattr(engine, "connect", flaky)
    wait_until_ready(engine, timeout_s=30)
    assert not refusals


@contextmanager
def _closing_listener() -> Iterator[int]:
    """A port that accepts and then hangs up, as a Docker published port does while the Postgres
    behind it boots."""
    done = threading.Event()
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(0.05)

        def hang_up() -> None:
            while not done.is_set():
                with suppress(TimeoutError):
                    conn, _ = server.accept()
                    with conn:
                        conn.recv(1024)

        thread = threading.Thread(target=hang_up)
        thread.start()
        try:
            yield server.getsockname()[1]
        finally:
            done.set()
            thread.join()


def test_ac7_a_port_that_hangs_up_is_retried_until_the_timeout() -> None:
    with _closing_listener() as port:
        booting = create_engine(make_url(db_url_for_tests()).set(host="127.0.0.1", port=port))
        started = time.monotonic()
        with pytest.raises(OperationalError, match="server closed the connection"):
            wait_until_ready(booting, timeout_s=1.5)
        assert time.monotonic() - started >= 1.0
        booting.dispose()


def test_ac7_other_connection_errors_are_not_retried() -> None:
    wrong = create_engine(make_url(db_url_for_tests()).set(database="no_such_db_devcopy"))
    started = time.monotonic()
    with pytest.raises(OperationalError, match="does not exist"):
        wait_until_ready(wrong, timeout_s=30)
    assert time.monotonic() - started < 1
    wrong.dispose()


@pytest.fixture
def record_mode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("NYCHOTELS_E2E_RECORD", "1")
    monkeypatch.setattr(recording, "RECORDINGS", tmp_path)


def test_ac8_a_busy_source_fails_the_scenario_before_any_paid_step(
    source: URL, record_mode: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def paid(*args: object) -> None:
        raise AssertionError("credentials loaded: a paid step could follow")

    monkeypatch.setattr(recording, "_credentials", paid)
    with (
        _holding(source) as pid,
        pytest.raises(pytest.fail.Exception, match=rf"pid {pid} \(holder-app"),
        recording.scenario_db("devcopy_t", monkeypatch),
    ):
        pass


def test_ac8_the_scenario_waits_for_postgres_before_its_first_query(
    source: URL, record_mode: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Waited(Exception):
        pass

    def wait(admin: Engine) -> None:
        raise Waited

    monkeypatch.setattr(recording, "wait_until_ready", wait)
    monkeypatch.setattr(recording, "_exists", None)  # any earlier query would call it
    with pytest.raises(Waited), recording.scenario_db("devcopy_t", monkeypatch):
        pass
