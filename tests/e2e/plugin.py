"""E2E pytest plugin (spec 11; loaded by tests/conftest.py): live spend cap, the `e2e`
fixture and `var/e2e/report.md`.

Only invocations that select a `live` scenario reset the ledger and write the report, so a
`make check` (replay scenarios only) never clobbers the last live report.
"""

from __future__ import annotations

import os
from collections.abc import Generator

import pytest
from e2e.scenario_registry import (
    ATTR,
    REPORT_FILE,
    E2ERun,
    Ledger,
    Refused,
    Result,
    Scenario,
    recording,
    render_report,
)

_RUN = pytest.StashKey[E2ERun]()
_OUTCOME = pytest.StashKey[str]()
_REPORT = pytest.StashKey[str]()


class _State:
    ledger: Ledger | None = None
    results: list[Result] = []


def _require_env() -> None:
    """Spec 24: a live session refuses a mixed dev/prod setup before anything runs."""
    from nychotels import env_check
    from nychotels.settings import load_settings

    try:
        report = env_check.check(load_settings(), os.environ)
    except env_check.EnvConfigError as exc:
        pytest.exit(str(exc), returncode=2)
    if not report.ok:
        pytest.exit(report.render(), returncode=2)


def _meta(item: pytest.Item) -> Scenario | None:
    return getattr(getattr(item, "obj", None), ATTR, None)


def pytest_collection_finish(session: pytest.Session) -> None:
    if any((m := _meta(i)) is not None and m.mode == "live" for i in session.items):
        _require_env()
        _State.ledger = Ledger()
        _State.ledger.reset()
        _State.results = []


def pytest_runtest_setup(item: pytest.Item) -> None:
    meta = _meta(item)
    if meta is None or meta.mode != "live" or _State.ledger is None or not recording():
        return  # replays spend nothing: only a recording invocation is capped
    try:
        _State.ledger.admit(meta)
    except Refused as e:
        item.stash[_OUTCOME] = "refused"
        pytest.fail(str(e), pytrace=False)


@pytest.fixture
def e2e(request: pytest.FixtureRequest) -> E2ERun:
    meta = _meta(request.node)
    if meta is None:
        raise RuntimeError("the e2e fixture is for @scenario tests only")
    run = E2ERun(meta, _State.ledger if meta.mode == "live" else None)
    request.node.stash[_RUN] = run
    return run


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    meta = _meta(item)
    if meta is None or _State.ledger is None:
        return report
    failed_setup = call.when == "setup" and not report.passed
    if call.when == "call" or failed_setup:
        outcome = item.stash.get(_OUTCOME, report.outcome)
        run = item.stash.get(_RUN, None)
        _State.results.append(
            Result(
                name=meta.name,
                mode=meta.mode,
                outcome=outcome,
                counts=run.counts if run else {},
                cost_usd=run.cost_usd if run else 0.0,
                sections=run.sections if run else [],
            )
        )
    return report


def pytest_sessionfinish(session: pytest.Session) -> None:
    if _State.ledger is None:
        return
    REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    REPORT_FILE.write_text(render_report(_State.results, _State.ledger), encoding="utf-8")
    session.config.stash[_REPORT] = str(REPORT_FILE)


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    path = terminalreporter.config.stash.get(_REPORT, None)
    if path:
        terminalreporter.write_line(f"e2e report: {path}")
