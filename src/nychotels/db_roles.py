"""Login roles and the grant test (spec 24): `hotels db roles [--verify]`.

`ensure_logins` creates the three login roles (`pipeline_owner`, `site_reader`, `chat_api`) as
members of the NOLOGIN group roles the schema defines, with passwords from env vars. It is
idempotent: an existing login whose password still works is left alone; otherwise the password
is reset. Passwords reach the server only as a quoted literal (`psycopg.sql`) and results name
roles, never passwords. `verify_grants` asks the server, over `site_reader`'s and `chat_api`'s
own connections, what each may do, and lists every grant wider or narrower than the contract.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum

import psycopg
from psycopg import sql
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Connection, Engine, create_engine, make_url, text
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool


@dataclass(frozen=True)
class Login:
    name: str
    parent: str  # the NOLOGIN group role it joins
    password_var: str


LOGINS: tuple[Login, ...] = (
    Login("pipeline_owner", "app_pipeline", "PIPELINE_OWNER_PASSWORD"),
    Login("site_reader", "app_web", "SITE_READER_PASSWORD"),
    Login("chat_api", "app_chat", "CHAT_API_PASSWORD"),
)
WEB, CHAT = "site_reader", "chat_api"

# Neither the site nor the chat may SELECT anything in these schemas (`pipeline`: every table).
DENIED_SCHEMAS = frozenset({"evidence", "private", "audit", "ops", "pipeline"})
CHAT_SCHEMA = "chat"  # the chat's one writable schema; its tables live in the website repo
WEB_VIEW = "content.v_published_hotels"
CHAT_VIEW = "content.v_chat_search"
CHAT_WRITES = ("chat.conversations", "chat.messages")


class Outcome(StrEnum):
    CREATED = "created"
    UNCHANGED = "unchanged"
    PASSWORD_UPDATED = "password updated"


class RoleResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    login: str
    outcome: Outcome


class MissingPasswords(RuntimeError):
    """One or more password env vars are unset; nothing was created."""

    def __init__(self, names: list[str]) -> None:
        super().__init__(f"missing password env var(s): {', '.join(names)}")
        self.names = names


class MissingParent(RuntimeError):
    """A group role is absent: `hotels db init` has not run on this database."""


def prefixed(prefix: str) -> tuple[Login, ...]:
    """The same logins under other names (tests share a cluster with the real dev roles)."""
    return tuple(replace(login, name=f"{prefix}{login.name}") for login in LOGINS)


def missing_passwords(environ: Mapping[str, str], logins: tuple[Login, ...] = LOGINS) -> list[str]:
    return [login.password_var for login in logins if not environ.get(login.password_var)]


def login_url(owner_url: str | URL, login: str, password: str) -> URL:
    """The owner URL with another user and password: same host, database and query."""
    return make_url(owner_url).set(username=login, password=password)


def can_connect(url: URL) -> bool:
    engine = create_engine(url, poolclass=NullPool, connect_args={"connect_timeout": 10})
    try:
        with engine.connect():
            return True
    except Exception:
        return False
    finally:
        engine.dispose()


def _driver(conn: Connection) -> psycopg.Connection:
    raw = conn.connection.driver_connection
    assert isinstance(raw, psycopg.Connection)
    return raw


def ensure_logins(
    owner: Engine, environ: Mapping[str, str], logins: tuple[Login, ...] = LOGINS
) -> list[RoleResult]:
    """Create or update the login roles. Raises `MissingPasswords` before changing anything."""
    absent = missing_passwords(environ, logins)
    if absent:
        raise MissingPasswords(absent)
    results: list[RoleResult] = []
    with owner.connect() as conn:
        existing = {r[0] for r in conn.execute(text("SELECT rolname FROM pg_roles")).all()}
        for login in logins:
            if login.parent not in existing:
                raise MissingParent(f"{login.parent} does not exist: run `hotels db init` first")
        db = _driver(conn)
        for login in logins:
            password = environ[login.password_var]
            who, parent = sql.Identifier(login.name), sql.Identifier(login.parent)
            if login.name not in existing:
                db.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} IN ROLE {}").format(
                        who, sql.Literal(password), parent
                    )
                )
                outcome = Outcome.CREATED
            else:
                member = conn.execute(
                    text("SELECT pg_has_role(:r, :p, 'MEMBER')"),
                    {"r": login.name, "p": login.parent},
                ).scalar()
                if not member:
                    db.execute(sql.SQL("GRANT {} TO {}").format(parent, who))
                if can_connect(login_url(owner.url, login.name, password)):
                    outcome = Outcome.UNCHANGED
                else:
                    db.execute(
                        sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(
                            who, sql.Literal(password)
                        )
                    )
                    outcome = Outcome.PASSWORD_UPDATED
            results.append(RoleResult(login=login.name, outcome=outcome))
        db.commit()
    return results


def url_templates(owner_url: str | URL, logins: tuple[Login, ...] = LOGINS) -> dict[str, str]:
    """Connection-string templates with a `<password>` placeholder (no secrets)."""
    return {
        login.name: login_url(owner_url, login.name, "<password>")
        .render_as_string(hide_password=False)
        .replace("%3Cpassword%3E", "<password>")
        for login in logins
    }


class Finding(BaseModel):
    model_config = ConfigDict(frozen=True)

    obj: str
    login: str
    result: str

    def __str__(self) -> str:
        return f"{self.login}: {self.obj}: {self.result}"


def _relations(owner: Engine) -> dict[str, int]:
    """`schema.name` -> oid of every table, view and materialized view outside the system
    schemas. Privileges are asked by oid: resolving a name needs USAGE on its schema."""
    query = text(
        "SELECT n.nspname || '.' || c.relname, c.oid::bigint FROM pg_class c"
        " JOIN pg_namespace n ON n.oid = c.relnamespace"
        " WHERE c.relkind IN ('r','p','v','m')"
        " AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%'"
        " ORDER BY 1"
    )
    with owner.connect() as conn:
        return {r[0]: int(r[1]) for r in conn.execute(query).all()}


def _may(conn: Connection, oid: int, privilege: str) -> bool:
    return bool(
        conn.execute(
            text("SELECT has_table_privilege(current_user, CAST(:oid AS oid), :priv)"),
            {"oid": oid, "priv": privilege},
        ).scalar()
    )


def _check_login(
    engine: Engine, login: str, relations: dict[str, int], *, chat: bool
) -> list[Finding]:
    findings: list[Finding] = []

    def bad(rel: str, result: str) -> None:
        findings.append(Finding(obj=rel, login=login, result=result))

    with engine.connect() as conn:
        for rel, oid in relations.items():
            schema = rel.split(".", 1)[0]
            if schema in DENIED_SCHEMAS and _may(conn, oid, "SELECT"):
                bad(rel, "SELECT allowed (expected denied)")
            if not chat and schema == CHAT_SCHEMA and _may(conn, oid, "SELECT"):
                bad(rel, "SELECT allowed (expected denied)")
            if schema != CHAT_SCHEMA or not chat:
                for priv in ("INSERT", "UPDATE", "DELETE"):
                    if _may(conn, oid, priv):
                        bad(rel, f"{priv} allowed (expected denied)")
        view = CHAT_VIEW if chat else WEB_VIEW
        try:
            conn.execute(text(f"SELECT 1 FROM {view} LIMIT 0"))
        except Exception:
            conn.rollback()
            bad(view, "SELECT denied (expected allowed)")
        # The chat tables belong to the website repo: checked once its schema is applied.
        for rel in CHAT_WRITES if chat and CHAT_WRITES[0] in relations else ():
            if rel not in relations or not _may(conn, relations[rel], "INSERT"):
                bad(rel, "INSERT denied (expected allowed)")
    return findings


def verify_grants(
    owner: Engine, web: Engine, chat: Engine, *, web_login: str = WEB, chat_login: str = CHAT
) -> list[Finding]:
    """Check both logins over their own connections. An empty list means the contract holds."""
    relations = _relations(owner)
    return _check_login(web, web_login, relations, chat=False) + _check_login(
        chat, chat_login, relations, chat=True
    )
