"""Spec 24: `hotels db roles` idempotency and the grant test, on the local test database.

Logins here carry a test prefix: roles are cluster-wide and the developer's own `site_reader`
etc. must not change.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from conftest import db_url_for_tests
from sqlalchemy import Engine, text
from sqlalchemy.engine import URL

from nychotels import db_roles
from nychotels.db_roles import Outcome
from nychotels.store.db import make_engine

LOGINS = db_roles.prefixed("t24_")
PASSWORDS = {
    "PIPELINE_OWNER_PASSWORD": "pw-owner-1",
    "SITE_READER_PASSWORD": "pw-web-1",
    "CHAT_API_PASSWORD": "pw-chat-1",
}
WEB, CHAT = "t24_site_reader", "t24_chat_api"


def _drop(engine: Engine) -> None:
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        for login in LOGINS:
            conn.execute(text(f'DROP ROLE IF EXISTS "{login.name}"'))


@pytest.fixture
def owner(engine: Engine) -> Iterator[Engine]:
    _drop(engine)
    yield engine
    _drop(engine)


def _outcomes(results: list[db_roles.RoleResult]) -> dict[str, Outcome]:
    return {r.login: r.outcome for r in results}


def _url(login: str, password: str) -> URL:
    return db_roles.login_url(db_url_for_tests(), login, password)


def test_first_run_creates_the_logins_with_their_parent_roles(owner: Engine) -> None:
    results = db_roles.ensure_logins(owner, PASSWORDS, LOGINS)
    assert set(_outcomes(results).values()) == {Outcome.CREATED}
    with owner.connect() as conn:
        for login in LOGINS:
            member = conn.execute(
                text("SELECT pg_has_role(:r, :p, 'MEMBER')"), {"r": login.name, "p": login.parent}
            ).scalar()
            can_login = conn.execute(
                text("SELECT rolcanlogin FROM pg_roles WHERE rolname = :r"), {"r": login.name}
            ).scalar()
            assert member and can_login
    assert db_roles.can_connect(_url(WEB, "pw-web-1"))


def test_second_run_is_unchanged_and_a_new_password_replaces_the_old(owner: Engine) -> None:
    db_roles.ensure_logins(owner, PASSWORDS, LOGINS)
    again = db_roles.ensure_logins(owner, PASSWORDS, LOGINS)
    assert set(_outcomes(again).values()) == {Outcome.UNCHANGED}
    changed = {**PASSWORDS, "SITE_READER_PASSWORD": "pw-web-2"}
    third = _outcomes(db_roles.ensure_logins(owner, changed, LOGINS))
    assert third[WEB] is Outcome.PASSWORD_UPDATED
    assert third["t24_chat_api"] is Outcome.UNCHANGED
    assert db_roles.can_connect(_url(WEB, "pw-web-2"))
    assert not db_roles.can_connect(_url(WEB, "pw-web-1"))


def test_a_missing_password_creates_nothing(owner: Engine) -> None:
    partial = {k: v for k, v in PASSWORDS.items() if k != "CHAT_API_PASSWORD"}
    with pytest.raises(db_roles.MissingPasswords, match="CHAT_API_PASSWORD"):
        db_roles.ensure_logins(owner, partial, LOGINS)
    with owner.connect() as conn:
        n = conn.execute(
            text("SELECT count(*) FROM pg_roles WHERE rolname LIKE 't24\\_%'")
        ).scalar()
    assert n == 0


def test_templates_hold_no_password(owner: Engine) -> None:
    templates = db_roles.url_templates(db_url_for_tests(), LOGINS)
    assert set(templates) == {login.name for login in LOGINS}
    assert all("<password>" in t for t in templates.values())


def _engines(owner: Engine) -> tuple[Engine, Engine]:
    return (
        make_engine(_url(WEB, "pw-web-1").render_as_string(hide_password=False)),
        make_engine(_url(CHAT, "pw-chat-1").render_as_string(hide_password=False)),
    )


def test_verify_passes_and_then_fails_naming_a_widened_grant(owner: Engine) -> None:
    db_roles.ensure_logins(owner, PASSWORDS, LOGINS)
    web, chat = _engines(owner)
    try:
        assert db_roles.verify_grants(owner, web, chat, web_login=WEB, chat_login=CHAT) == []
        with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text("GRANT SELECT ON evidence.claims TO app_web"))
            try:
                found = db_roles.verify_grants(owner, web, chat, web_login=WEB, chat_login=CHAT)
            finally:
                conn.execute(text("REVOKE SELECT ON evidence.claims FROM app_web"))
        assert [(f.login, f.obj) for f in found] == [(WEB, "evidence.claims")]
        assert "SELECT allowed" in found[0].result
    finally:
        web.dispose()
        chat.dispose()


def test_verify_reports_a_missing_grant(owner: Engine) -> None:
    db_roles.ensure_logins(owner, PASSWORDS, LOGINS)
    web, chat = _engines(owner)
    try:
        with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(text("REVOKE INSERT ON chat.messages FROM app_chat"))
            try:
                found = db_roles.verify_grants(owner, web, chat, web_login=WEB, chat_login=CHAT)
            finally:
                conn.execute(text("GRANT INSERT ON chat.messages TO app_chat"))
        assert [(f.login, f.obj) for f in found] == [(CHAT, "chat.messages")]
    finally:
        web.dispose()
        chat.dispose()
