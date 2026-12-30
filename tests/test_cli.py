from __future__ import annotations

from contextlib import nullcontext

import pytest
from typer.testing import CliRunner

from nychotels.cli import app, pipeline
from nychotels.pipeline import stations
from nychotels.pipeline.stations import BackfillReport

runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_langfuse(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dev setup under test has no Langfuse, whatever the developer's shell exports."""
    for var in ("LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.parametrize(
    "args",
    [
        ["eval", "run", "--live"],
        ["eval", "run", "--record"],
        ["eval", "compare", "--role", "verifier_extract", "--models", "a,b"],
    ],
)
def test_live_evals_without_credentials_do_nothing(
    args: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert "nothing was run" in result.output


def test_eval_trials_need_live() -> None:
    result = runner.invoke(app, ["eval", "run", "--trials", "3"])
    assert result.exit_code == 1
    assert "--trials needs --live" in result.output


def test_live_run_without_credentials_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let a test reach a real run: no key means exit before any database work."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    result = runner.invoke(app, ["run"])
    assert result.exit_code == 1
    assert "nothing was run" in result.output


@pytest.mark.parametrize("option", [["--limit", "1"], ["--hotel", "x"], ["--queued"]])
def test_replay_takes_no_selection(option: list[str]) -> None:
    result = runner.invoke(app, ["run", "--replay", *option])
    assert result.exit_code == 1
    assert "no --limit, --hotel, --queued or --batch" in result.output


def test_review_serve_refuses_a_non_loopback_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEWER_ID", "kp")
    for host in ("0.0.0.0", "192.168.1.5", "localhost.example.com"):
        result = runner.invoke(app, ["review", "serve", "--host", host])
        assert result.exit_code == 1 and "loopback only" in result.output


def test_review_serve_refuses_without_reviewer_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REVIEWER_ID", raising=False)
    result = runner.invoke(app, ["review", "serve"])
    assert result.exit_code == 1 and "REVIEWER_ID is not set" in result.output


def test_refresh_without_credentials_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    result = runner.invoke(app, ["refresh", "--limit", "1"])
    assert result.exit_code == 1 and "nothing was run" in result.output


def test_force_expire_is_hidden_and_refuses_a_real_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert "--force-expire" not in runner.invoke(app, ["refresh", "--help"]).output
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@localhost:5433/nychotels")
    result = runner.invoke(app, ["refresh", "--force-expire", "room_count"])
    assert result.exit_code == 1 and "throwaway" in result.output


def test_refresh_places_validates_only_and_is_listed() -> None:
    bad = runner.invoke(app, ["sources", "refresh-places", "--only", "yelp"])
    assert bad.exit_code == 2 and "dohmh" in bad.output and "osm" in bad.output
    listed = runner.invoke(app, ["sources", "--help"])
    assert "refresh-places" in listed.output
    options = runner.invoke(app, ["sources", "refresh-places", "--help"])
    assert "--only" in options.output and "--force" in options.output


def test_run_summary_prints_the_places_pass_and_the_skip_message(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import uuid

    from nychotels.cli.render import print_summary
    from nychotels.pipeline.run_report import RunSummary
    from nychotels.settings import load_settings

    base = {
        "pipeline_run_id": uuid.uuid4(), "gathered": 0, "verified": 0, "published": 0,
        "needs_review": 0, "rejected": 0, "escalated": 0, "cost_usd": 0.0,
    }  # fmt: skip
    print_summary(RunSummary(**base, placed=3), load_settings())
    assert "places pass: 3 hotel(s)" in capsys.readouterr().out
    note = "places: run hotels sources refresh-places (dohmh: no snapshot)"
    print_summary(RunSummary(**base, places_note=note), load_settings())
    assert note in capsys.readouterr().err


def test_run_places_only_is_listed_and_does_not_combine_with_replay() -> None:
    assert "--places-only" in runner.invoke(app, ["run", "--help"]).output
    both = runner.invoke(app, ["run", "--places-only", "--replay"])
    assert both.exit_code == 1 and "do not combine" in both.output


def test_backfill_stations_prints_what_happened_to_each_hotel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = BackfillReport(recorded=["a"], skipped=["b"], left=[("c", "why not")])
    monkeypatch.setattr(stations, "backfill", lambda _deps: report)  # no database is touched
    # real tracing setup and shutdown would leak into the later span tests
    monkeypatch.setattr(pipeline, "traced", nullcontext)
    result = runner.invoke(app, ["backfill-stations"])
    assert result.exit_code == 0, result.output
    assert "a: stations recorded" in result.output
    assert "c: left unchanged: why not" in result.output
    assert "recorded 1  already current 1  left unchanged 1" in result.output
