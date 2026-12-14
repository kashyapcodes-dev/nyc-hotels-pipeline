"""Spec 24: host classification, the refusal matrix, auto-run in live commands, restore plan, env tag."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from typer.testing import CliRunner

from nychotels import env_check
from nychotels.audit import backup
from nychotels.cli import app
from nychotels.cli import common as cli_common
from nychotels.env_check import EnvConfigError, HostClass, classify
from nychotels.harness import tracing
from nychotels.pipeline import live_check, session
from nychotels.pipeline.live_check import NoRecording
from nychotels.pipeline.session import ReplayError
from nychotels.settings import Settings, load_settings

runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_langfuse(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dev setup under test has no Langfuse, whatever the developer's shell exports."""
    for var in ("LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)


LOCAL_DB = "postgresql+psycopg://u:pw-local@localhost:5433/hotels"
NEON_DB = "postgresql+psycopg://owner:s3cr3t-pw@ep-x.us-east-2.aws.neon.tech/neondb?sslmode=require"
KEYS = {"LANGFUSE_PUBLIC_KEY": "pk", "LANGFUSE_SECRET_KEY": "sk"}


@pytest.mark.parametrize(
    ("value", "kind", "expected"),
    [
        ("postgresql://u:p@localhost/db", "db", HostClass.LOCAL),
        ("postgresql://u:p@127.0.0.1:5433/db", "db", HostClass.LOCAL),
        ("postgresql://u:p@[::1]:5433/db", "db", HostClass.LOCAL),
        (NEON_DB, "db", HostClass.NEON),
        ("postgresql://u:p@neon.tech.evil.example/db", "db", HostClass.UNKNOWN),
        ("postgresql://u:p@localhost.evil.example/db", "db", HostClass.UNKNOWN),
        ("postgresql+psycopg://u:p@x@ep-1.neon.tech/db", "db", HostClass.NEON),
        ("postgresql://u:p@evil.example@localhost/db", "db", HostClass.LOCAL),
        ("", "db", HostClass.UNKNOWN),
        ("not a url", "db", HostClass.UNKNOWN),
        ("http://localhost:3001", "langfuse", HostClass.LOCAL),
        ("https://x.langfuse.com", "langfuse", HostClass.CLOUD),
        ("https://cloud.langfuse.com", "langfuse", HostClass.CLOUD),
        ("https://notlangfuse.com", "langfuse", HostClass.UNKNOWN),
        ("https://langfuse.com.evil.example", "langfuse", HostClass.UNKNOWN),
        ("", "langfuse", HostClass.NONE),
    ],
)
def test_classify(value: str, kind: env_check.Kind, expected: HostClass) -> None:
    assert classify(value, kind) is expected


def test_allowlists_extend_the_rules() -> None:
    tailscale = "http://100.64.1.2:3001"
    assert classify(tailscale, "langfuse") is HostClass.UNKNOWN
    assert classify(tailscale, "langfuse", dev_hosts={"100.64.1.2"}) is HostClass.LOCAL
    cloud = classify("https://lf.example.org", "langfuse", prod_hosts={"lf.example.org"})
    assert cloud is HostClass.CLOUD
    neon = classify("postgresql://u@db.example.org/x", "db", prod_hosts={"db.example.org"})
    assert neon is HostClass.NEON
    assert classify("postgresql://u@box.lan/x", "db") is HostClass.UNKNOWN  # in neither list


def _settings(owner: str = LOCAL_DB, **urls: str) -> Settings:
    env = {"DATABASE_URL": owner}
    env |= {f"DATABASE_URL_{k.upper()}": v for k, v in urls.items()}
    return load_settings(environ=env)


LF = {
    "local": {"LANGFUSE_BASE_URL": "http://localhost:3001", **KEYS},
    "cloud": {"LANGFUSE_BASE_URL": "https://cloud.langfuse.com", **KEYS},
    "none": {},
    "unknown": {"LANGFUSE_BASE_URL": "https://lf.evil.example", **KEYS},
}
MATRIX = {  # (db, langfuse) -> env, None = refused
    ("local", "local"): "dev",
    ("local", "cloud"): None,
    ("local", "none"): "dev",
    ("local", "unknown"): None,
    ("neon", "local"): None,
    ("neon", "cloud"): "prod",
    ("neon", "none"): None,
    ("neon", "unknown"): None,
    ("unknown", "local"): None,
    ("unknown", "cloud"): None,
    ("unknown", "none"): None,
    ("unknown", "unknown"): None,
}
DB = {"local": LOCAL_DB, "neon": NEON_DB, "unknown": "postgresql://u:pw-box@box.lan/x"}


@pytest.mark.parametrize(("db", "lf"), list(MATRIX))
def test_refusal_matrix(db: str, lf: str) -> None:
    report = env_check.check(_settings(DB[db]), LF[lf])
    assert report.env == MATRIX[db, lf]
    assert report.ok is (MATRIX[db, lf] is not None)
    text = report.render()
    for secret in ("pw-local", "s3cr3t", "pw-box", "owner:", "sslmode", "sk"):
        assert secret not in text


def test_disagreeing_db_urls_are_refused_with_classes_only() -> None:
    report = env_check.check(_settings(NEON_DB, chat=LOCAL_DB), LF["cloud"])
    assert not report.ok
    assert report.refusal and "owner=neon" in report.refusal and "chat=local" in report.refusal
    assert "s3cr3t" not in report.render() and "pw-local" not in report.render()


def test_a_host_in_both_lists_is_a_config_error() -> None:
    env = {
        "DATABASE_URL": LOCAL_DB,
        "NYCHOTELS__ENV__DEV_HOSTS": '["x.lan"]',
        "NYCHOTELS__ENV__PROD_HOSTS": '["x.lan"]',
    }
    with pytest.raises(EnvConfigError):
        env_check.check(load_settings(environ=env), {})


def test_tailscale_langfuse_is_refused_until_listed() -> None:
    lf = {"LANGFUSE_BASE_URL": "http://100.64.1.2:3001", **KEYS}
    assert not env_check.check(_settings(), lf).ok
    listed = load_settings(
        environ={"DATABASE_URL": LOCAL_DB, "NYCHOTELS__ENV__DEV_HOSTS": '["100.64.1.2"]'}
    )
    report = env_check.check(listed, lf)
    assert report.env == "dev"


def test_cli_check_exits_2_on_a_mixed_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", NEON_DB)
    for k, v in LF["local"].items():
        monkeypatch.setenv(k, v)
    result = runner.invoke(app, ["env", "check"])
    assert result.exit_code == 2
    assert "database is neon, langfuse is local" in result.output
    assert "s3cr3t" not in result.output and "owner:" not in result.output


def test_cli_check_ok_on_the_dev_setup() -> None:
    result = runner.invoke(app, ["env", "check"])
    assert result.exit_code == 0, result.output
    assert "env: dev" in result.output


LIVE_COMMANDS = [
    ["run"],
    ["gather", "x"],
    ["verify", "x"],
    ["eval", "run", "--live"],
    ["eval", "compare", "--role", "chat", "--models", "a,b"],
    ["db", "restore", "DUMP", "--yes"],
]
REPLAY_COMMANDS = [["run", "--replay"], ["gather", "x", "--replay"]]


def _spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    real = env_check.check

    def spy(settings: Settings, environ: Any) -> env_check.EnvReport:
        calls.append("check")
        return real(settings, environ)

    monkeypatch.setattr(env_check, "check", spy)
    return calls


@pytest.mark.parametrize("args", LIVE_COMMANDS)
def test_live_commands_refuse_a_mixed_setup_before_any_work(
    args: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DATABASE_URL", NEON_DB)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    for k, v in LF["local"].items():
        monkeypatch.setenv(k, v)
    calls = _spy(monkeypatch)
    dump = tmp_path / "a.dump"
    dump.write_bytes(b"")
    result = runner.invoke(app, [str(dump) if a == "DUMP" else a for a in args])
    assert result.exit_code == 2, result.output
    assert calls == ["check"]
    assert "mixed setup" in result.output


@pytest.mark.parametrize("args", REPLAY_COMMANDS)
def test_replay_commands_skip_the_check(args: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def no_recording(*_: object) -> None:
        raise NoRecording("stubbed")

    async def no_replay(*_: object) -> None:
        raise ReplayError("stubbed")

    calls = _spy(monkeypatch)
    monkeypatch.setattr(live_check, "require_recording", no_recording)
    monkeypatch.setattr(session, "replay", no_replay)
    monkeypatch.setattr(cli_common, "shutdown_tracing", lambda: None)  # keep the shared provider
    result = runner.invoke(app, args)
    assert result.exit_code == 1 and "stubbed" in result.output
    assert calls == []


def test_restore_plan_for_neon_and_local() -> None:
    neon, local = backup.plan_restore(neon=True), backup.plan_restore(neon=False)
    assert neon.no_acl and not neon.snapshots and neon.then == ("db init", "db roles")
    assert not local.no_acl and local.snapshots and local.then == ()
    assert backup.restore_args(neon.no_acl)[-2:] == ["--no-owner", "--no-acl"]
    assert "--no-acl" not in backup.restore_args(local.no_acl)


class _Recorder:
    def __init__(self) -> None:
        self.no_acl: list[bool] = []

    def dump(self, url: str, out: Path) -> None: ...

    def restore(self, url: str, dump: Path, *, no_acl: bool = False) -> None:
        self.no_acl.append(no_acl)


def test_restore_to_neon_skips_the_snapshots_tar(tmp_path: Path) -> None:
    dump = tmp_path / "a.dump"
    dump.write_bytes(b"")  # no matching tar: fine for neon
    snaps, fake = tmp_path / "snaps", _Recorder()
    plan = backup.plan_restore(neon=True)
    backup.restore("u", dump, snapshot_dir=snaps, transport=fake, plan=plan)
    assert fake.no_acl == [True] and not snaps.exists()
    with pytest.raises(backup.BackupError, match="snapshot tar"):
        backup.restore("u", dump, snapshot_dir=snaps, transport=fake)


def _tags(span: ReadableSpan) -> tuple[str, ...]:
    return tuple(cast(Sequence[str], (span.attributes or {})["langfuse.trace.tags"]))


@pytest.mark.parametrize("env", ["prod", "dev", None])
def test_every_span_carries_the_env_tag(env: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    """`env` None means dev. Own provider: CLI tests elsewhere shut the shared one down."""
    want = env or "dev"
    exporter = InMemorySpanExporter()
    monkeypatch.setattr(tracing, "_provider", None)
    provider = tracing.init_tracing("t", exporter=exporter, env=env)
    try:
        with tracing.grouped("s", "chat.turn", ["a"]), tracing.span("inner"):
            pass
        with tracing.span("outside"):
            pass
        provider.force_flush()
        spans = exporter.get_finished_spans()
        assert {s.name for s in spans} == {"inner", "outside"}
        for s in spans:
            assert f"env:{want}" in _tags(s)
            assert s.resource.attributes["deployment.environment"] == want
        inner = next(s for s in spans if s.name == "inner")
        assert set(_tags(inner)) == {"a", f"env:{want}"}
    finally:
        provider.shutdown()
