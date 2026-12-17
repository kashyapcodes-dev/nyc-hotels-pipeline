"""Database connections and schema bootstrap.

`init_db` applies db/schema.sql once, then every db/migrations/NNN_*.sql not yet
recorded in public.schema_migrations, in filename order, each in its own
transaction, then upserts config/brands.yaml into core.brands. Running it again
changes nothing.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Connection, Engine, create_engine, make_url, text
from sqlalchemy.exc import DBAPIError

from nychotels.domain.brands import BrandCatalog
from nychotels.paths import PACKAGE_ROOT
from nychotels.settings import load_brands
from nychotels.store.catalog_repo import BrandRepo, MigrationRepo

SCHEMA_PATH = PACKAGE_ROOT / "db" / "schema.sql"
MIGRATIONS_DIR = PACKAGE_ROOT / "db" / "migrations"
SCHEMA_VERSION = "000_schema"


def make_engine(url: str) -> Engine:
    return create_engine(url, pool_pre_ping=True)


def recover(conn: Connection) -> None:
    """Make a long-lived connection usable again after its server session died (killed, or the
    server restarted). A healthy one keeps its session.

    Call it before handing the connection to new work: a session that died while idle is only
    found by using it, so this pings (one round trip).

    SQLAlchemy refuses every later statement on an invalidated connection until it is rolled
    back. The reconnected session gets the isolation level back: the run's log connection must
    stay autocommit, or its rows hold locks that deadlock the gate."""
    if not conn.invalidated:
        try:
            conn.execute(text("SELECT 1"))
        except DBAPIError:
            if not conn.invalidated:  # not a lost session: a real error
                raise
        else:
            return
    level = conn.get_execution_options().get("isolation_level")
    conn.rollback()
    if level is not None:
        conn.execution_options(isolation_level=level)


def _run_script(conn: Connection, sql: str) -> None:
    """Execute a multi-statement SQL file (no parameters) on the raw DBAPI cursor."""
    dbapi = conn.connection.dbapi_connection
    assert dbapi is not None
    cur = dbapi.cursor()
    try:
        cur.execute(sql)
    finally:
        cur.close()


def init_db(
    engine: Engine,
    schema_path: Path = SCHEMA_PATH,
    migrations_dir: Path = MIGRATIONS_DIR,
    brands: BrandCatalog | None = None,
) -> list[str]:
    """Apply schema + pending migrations, then upsert the brand catalogue (config/brands.yaml,
    spec 13; idempotent). Returns the versions applied by this call."""
    applied: list[str] = []
    with engine.begin() as conn:
        repo = MigrationRepo(conn)
        if not repo.is_initialized():
            _run_script(conn, schema_path.read_text())
            repo.record(SCHEMA_VERSION)
            applied.append(SCHEMA_VERSION)
    for path in sorted(migrations_dir.glob("*.sql")):
        with engine.begin() as conn:
            repo = MigrationRepo(conn)
            if path.stem in repo.applied():
                continue
            _run_script(conn, path.read_text())
            repo.record(path.stem)
            applied.append(path.stem)
    with engine.begin() as conn:
        if conn.execute(text("SELECT to_regclass('core.brands')")).scalar_one() is not None:
            BrandRepo(conn).upsert(brands or load_brands())
    return applied


@contextmanager
def ephemeral_database(url: str, suffix: str = "_replay") -> Iterator[Engine]:
    """A fresh, initialized `<database><suffix>` next to `url`'s database, dropped on exit.
    `run --replay` uses it so the real database is never touched."""
    base = make_url(url)
    target = base.set(database=f"{base.database}{suffix}")
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    drop = text(f'DROP DATABASE IF EXISTS "{target.database}" WITH (FORCE)')
    engine: Engine | None = None
    try:
        with admin.connect() as c:
            c.execute(drop)
            c.execute(text(f'CREATE DATABASE "{target.database}"'))
        engine = make_engine(target.render_as_string(hide_password=False))
        init_db(engine)
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        with admin.connect() as c:
            c.execute(drop)
        admin.dispose()
