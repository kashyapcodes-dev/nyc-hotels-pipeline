"""`recover` makes a connection usable again after its server session died mid-run."""

from __future__ import annotations

import pytest
from sqlalchemy import Connection, Engine, text
from sqlalchemy.exc import DBAPIError, PendingRollbackError

from nychotels.store.db import recover


def _pid(conn: Connection) -> int:
    return conn.execute(text("SELECT pg_backend_pid()")).scalar_one()


def _kill(engine: Engine, pid: int) -> None:
    with engine.begin() as admin:
        admin.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})


def test_ac2_ac3_recovered_connection_reconnects_and_writes_are_visible(engine: Engine) -> None:
    with engine.connect() as raw:
        conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        conn.execute(text("CREATE TABLE IF NOT EXISTS public.recover_marker (id int)"))
        conn.execute(text("TRUNCATE public.recover_marker"))
        _kill(engine, _pid(conn))
        with pytest.raises(DBAPIError):
            conn.execute(text("SELECT 1"))
        with pytest.raises(PendingRollbackError):
            conn.execute(text("SELECT 1"))

        recover(conn)

        conn.execute(text("INSERT INTO public.recover_marker VALUES (1)"))
        with engine.connect() as other:  # no commit on `conn`: still autocommit
            count = "SELECT count(*) FROM public.recover_marker"
            assert other.execute(text(count)).scalar_one() == 1
        conn.execute(text("DROP TABLE public.recover_marker"))


def test_ac4_healthy_connection_keeps_its_session(engine: Engine) -> None:
    with engine.connect() as raw:
        conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        pid = _pid(conn)
        recover(conn)
        assert _pid(conn) == pid


def test_ac2_a_session_that_died_unnoticed_is_replaced(engine: Engine) -> None:
    with engine.connect() as raw:
        conn = raw.execution_options(isolation_level="AUTOCOMMIT")
        pid = _pid(conn)
        _kill(engine, pid)  # nothing has run since: SQLAlchemy still thinks it is alive

        recover(conn)

        assert _pid(conn) != pid
        assert conn.get_execution_options()["isolation_level"] == "AUTOCOMMIT"
