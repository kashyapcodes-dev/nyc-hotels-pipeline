"""Backup transports (F24) with fakes (no docker, no pg tools), and the ops view enum."""

from __future__ import annotations

import subprocess
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import pytest

from nychotels.audit import backup
from nychotels.audit.report import VIEWS
from nychotels.store.audit_repo import OpsView

URL = "postgresql+psycopg://me:s3cret@db.example:5432/hotels"


class FakeTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Path]] = []

    def dump(self, url: str, out: Path) -> None:
        self.calls.append(("dump", url, out))
        out.write_bytes(b"dump")

    def restore(self, url: str, dump: Path, *, no_acl: bool = False) -> None:
        self.calls.append(("restore", url, dump))


def test_backup_and_restore_go_through_the_given_transport(tmp_path: Path) -> None:
    fake = FakeTransport()
    snaps = tmp_path / "snaps"
    snaps.mkdir()
    (snaps / "a.html").write_text("x")
    out = backup.backup(
        URL,
        out_dir=tmp_path / "b",
        snapshot_dir=snaps,
        now=datetime(2026, 12, 1, tzinfo=UTC),
        transport=fake,
    )
    assert out.dump.read_bytes() == b"dump"
    with tarfile.open(out.snapshots) as tar:
        assert "./a.html" in tar.getnames()
    (snaps / "a.html").unlink()
    backup.restore(URL, out.dump, snapshot_dir=snaps, transport=fake)
    assert [c[0] for c in fake.calls] == ["dump", "restore"]
    assert all(c[1] == URL for c in fake.calls)
    assert (snaps / "a.html").read_text() == "x"


def _capture(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], dict[str, str] | None]]:
    seen: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
        seen.append((cmd, kw.get("env")))  # type: ignore[arg-type]
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(backup.subprocess, "run", fake_run)
    return seen


def test_docker_exec_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture(monkeypatch)
    backup.DockerExec().dump(URL, tmp_path / "o.dump")
    cmd, _ = seen[0]
    assert cmd[:6] == ["docker", "compose", "exec", "-T", "db", "pg_dump"]
    assert cmd[-4:] == ["-U", "me", "-d", "hotels"]


def test_direct_url_keeps_password_off_the_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture(monkeypatch)
    dump = tmp_path / "o.dump"
    dump.write_bytes(b"")
    backup.DirectUrl().dump(URL, dump)
    backup.DirectUrl().restore(URL, dump)
    for cmd, env in seen:
        assert "s3cret" not in " ".join(cmd)
        assert cmd[-2:] == ["-d", "postgresql://me@db.example:5432/hotels"]
        assert env and env["PGPASSWORD"] == "s3cret"
    assert seen[0][0][:2] == ["pg_dump", "-Fc"]
    assert seen[1][0][0] == "pg_restore"


def test_transport_registry_covers_every_name() -> None:
    assert set(backup.TRANSPORTS) == set(backup.TransportName)
    assert backup.TRANSPORTS[backup.TransportName.DOCKER] is backup.DockerExec


def test_ops_view_enum_matches_report_views() -> None:
    assert {k: spec.view for k, spec in VIEWS.items()} == {m.name.lower(): m for m in OpsView}
