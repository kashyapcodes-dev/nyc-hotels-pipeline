"""`hotels db backup|restore` (spec 12): pg_dump of the database plus a tar of the raw evidence.

Both files share one UTC timestamp: `var/backups/<ts>.dump` (pg_dump -Fc, run inside the
compose `db` container by default) and `<ts>.snapshots.tar` (tar of `var/snapshots`). Restore
puts both back; the dump is applied with `pg_restore --clean --if-exists`. Onto Neon (spec 24)
only the database is restored: `--no-acl` joins `--no-owner`, the snapshots tar is skipped, and
`db init` and `db roles` run afterwards (`plan_restore`).

How pg_dump/pg_restore reach the database is a `PgDumpTransport`: `DockerExec` (the default:
`docker compose exec` into the `db` service) or `DirectUrl` (the local pg tools against the
URL, for a managed Postgres such as Neon). Everything else here is transport-independent.
"""

from __future__ import annotations

import os
import subprocess
import tarfile
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict
from sqlalchemy import make_url

from nychotels.paths import PROJECT_ROOT

BACKUP_DIR = PROJECT_ROOT / "var" / "backups"
SNAPSHOT_DIR = PROJECT_ROOT / "var" / "snapshots"
TAR_SUFFIX = ".snapshots.tar"
SERVICE = "db"
COMPOSE_EXEC = ["docker", "compose", "exec", "-T", SERVICE]


class BackupError(RuntimeError):
    pass


class BackupResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    dump: Path
    snapshots: Path

    def sizes(self) -> dict[str, int]:
        return {p.name: p.stat().st_size for p in (self.dump, self.snapshots)}


class PgDumpTransport(Protocol):
    def dump(self, url: str, out: Path) -> None:
        """pg_dump -Fc of the database at `url` into the file `out`."""
        ...

    def restore(self, url: str, dump: Path, *, no_acl: bool = False) -> None:
        """pg_restore --clean --if-exists --no-owner [--no-acl] of `dump` into the database at `url`."""
        ...


def _run(
    cmd: list[str], *, env: dict[str, str] | None, stdin: Path | None, stdout: Path | None
) -> None:
    with (
        stdin.open("rb") if stdin else open("/dev/null", "rb") as i,
        stdout.open("wb") if stdout else open("/dev/null", "wb") as o,
    ):
        done = subprocess.run(
            cmd, stdin=i, stdout=o, stderr=subprocess.PIPE, cwd=PROJECT_ROOT, env=env
        )
    if done.returncode != 0:
        raise BackupError(f"{cmd[0]} failed: {done.stderr.decode()[-500:].strip()}")


def restore_args(no_acl: bool) -> list[str]:
    """The pg_restore program and flags (the target comes after)."""
    return ["pg_restore", "--clean", "--if-exists", "--no-owner", *(["--no-acl"] if no_acl else [])]


class RestorePlan(BaseModel):
    """What a restore does for a target class: pure, so tests need no database."""

    model_config = ConfigDict(frozen=True)

    no_acl: bool
    snapshots: bool  # extract the snapshots tar into var/snapshots
    then: tuple[str, ...]  # `hotels` subcommands to run afterwards


def plan_restore(*, neon: bool) -> RestorePlan:
    if neon:
        return RestorePlan(no_acl=True, snapshots=False, then=("db init", "db roles"))
    return RestorePlan(no_acl=False, snapshots=True, then=())


class DockerExec:
    """Default: run the pg tools inside the compose `db` container (no local pg install), or
    inside `container` when one is named."""

    def __init__(self, container: str | None = None) -> None:
        self.container = container

    def _exec(self, *args: str, stdin: Path | None = None, stdout: Path | None = None) -> None:
        target = ["docker", "exec", "-i", self.container] if self.container else COMPOSE_EXEC
        cmd = [*target, *args]
        _run(cmd, env=None, stdin=stdin, stdout=stdout)

    def dump(self, url: str, out: Path) -> None:
        user, database = _pg(url)
        self._exec("pg_dump", "-Fc", "-U", user, "-d", database, stdout=out)

    def restore(self, url: str, dump: Path, *, no_acl: bool = False) -> None:
        user, database = _pg(url)
        self._exec(*restore_args(no_acl), "-U", user, "-d", database, stdin=dump)


class DirectUrl:
    """Local `pg_dump`/`pg_restore` binaries against the URL itself (the password goes in
    PGPASSWORD, not on the command line)."""

    def _target(self, url: str) -> tuple[list[str], dict[str, str]]:
        _pg(url)  # validates user and database
        u = make_url(url).set(drivername="postgresql")  # drop the SQLAlchemy driver suffix
        env = dict(os.environ)
        if u.password:
            env["PGPASSWORD"] = u.password
        return ["-d", u._replace(password=None).render_as_string(hide_password=False)], env

    def dump(self, url: str, out: Path) -> None:
        target, env = self._target(url)
        _run(["pg_dump", "-Fc", *target], env=env, stdin=None, stdout=out)

    def restore(self, url: str, dump: Path, *, no_acl: bool = False) -> None:
        target, env = self._target(url)
        _run([*restore_args(no_acl), *target], env=env, stdin=dump, stdout=None)


class TransportName(StrEnum):
    DOCKER = "docker"
    DIRECT = "direct"


TRANSPORTS: dict[TransportName, type[PgDumpTransport]] = {
    TransportName.DOCKER: DockerExec,
    TransportName.DIRECT: DirectUrl,
}


def _pg(url: str) -> tuple[str, str]:
    u = make_url(url)
    if not u.database or not u.username:
        raise BackupError("DATABASE_URL needs a user and a database name")
    return u.username, u.database


def backup(
    url: str,
    *,
    out_dir: Path = BACKUP_DIR,
    snapshot_dir: Path = SNAPSHOT_DIR,
    now: datetime | None = None,
    transport: PgDumpTransport | None = None,
) -> BackupResult:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)
    dump, tar_path = out_dir / f"{stamp}.dump", out_dir / f"{stamp}{TAR_SUFFIX}"
    (transport or DockerExec()).dump(url, dump)
    with tarfile.open(tar_path, "w") as tar:
        if snapshot_dir.exists():
            tar.add(snapshot_dir, arcname=".")
    return BackupResult(dump=dump, snapshots=tar_path)


def restore(
    url: str,
    dump: Path,
    *,
    snapshot_dir: Path = SNAPSHOT_DIR,
    transport: PgDumpTransport | None = None,
    plan: RestorePlan | None = None,
) -> None:
    """Replace the database objects and, unless `plan` says otherwise, the snapshot files."""
    plan = plan or plan_restore(neon=False)
    if not dump.is_file():
        raise BackupError(f"no such dump: {dump}")
    tar_path = dump.with_name(dump.name.removesuffix(".dump") + TAR_SUFFIX)
    if plan.snapshots and not tar_path.is_file():
        raise BackupError(f"matching snapshot tar not found: {tar_path.name}")
    (transport or DockerExec()).restore(url, dump, no_acl=plan.no_acl)
    if not plan.snapshots:
        return
    if snapshot_dir.exists():
        for child in snapshot_dir.iterdir():
            _remove(child)
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path) as tar:
        tar.extractall(snapshot_dir, filter="data")


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        for child in path.iterdir():
            _remove(child)
        path.rmdir()
    else:
        path.unlink()
