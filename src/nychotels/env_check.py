"""Environment guard (spec 24): classify the DB and Langfuse hosts and refuse mixed setups.

`classify(value, ...)` is pure: a URL or host in, a `HostClass` out. `check(settings, environ)`
applies the matrix of spec 24 (dev = local DB with a local or no Langfuse; prod = Neon with
Langfuse Cloud; every other pairing is refused) and returns an `EnvReport`. Reports hold host
classes and bare hosts only, never a user, password or query string. The CLI calls this before
every live command (`cli/common.require_env`); replay commands and `make check` do not.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from enum import StrEnum
from typing import Literal
from urllib.parse import SplitResult, urlsplit

from pydantic import BaseModel, ConfigDict

from nychotels.domain.roles import DbRole
from nychotels.settings import EnvSettings, MissingConfig, Settings

LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
NEON_SUFFIX = ".neon.tech"
LANGFUSE_SUFFIX = ".langfuse.com"
LANGFUSE_VARS = ("LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")

Env = Literal["dev", "prod"]
Kind = Literal["db", "langfuse"]


class HostClass(StrEnum):
    LOCAL = "local"
    NEON = "neon"
    CLOUD = "cloud"
    NONE = "none"
    UNKNOWN = "unknown"


class EnvConfigError(ValueError):
    """The `[env]` allowlists contradict each other."""


class EnvReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    env: Env | None  # None when refused
    profile: str | None
    db_host: str  # owner URL: host[:port] only
    db_classes: dict[str, HostClass]  # per DB URL that is set (owner, web, chat)
    langfuse_host: str
    langfuse: HostClass
    refusal: str | None = None

    @property
    def ok(self) -> bool:
        return self.refusal is None

    def render(self) -> str:
        urls = ", ".join(f"{k}={v.value}" for k, v in self.db_classes.items())
        lines = [
            f"env: {self.env or 'REFUSED'}",
            f"  database: {self.db_host or '-'}  ({urls})",
            f"  langfuse: {self.langfuse_host or '-'}  ({self.langfuse.value})",
            f"  profile:  {self.profile or '-'}",
        ]
        if self.refusal:
            lines.append(f"refused: {self.refusal}")
        return "\n".join(lines)


def _split(value: str) -> SplitResult:
    value = value.strip()
    return urlsplit(value if "://" in value else f"//{value}")


def host_of(value: str) -> str:
    """The lowercase host of a URL or bare host; '' when there is none or it is malformed."""
    try:
        return (_split(value).hostname or "").lower() if value.strip() else ""
    except ValueError:
        return ""


def host_port(value: str) -> str:
    """host[:port] for display; no user, password, path or query."""
    host = host_of(value)
    if not host:
        return ""
    try:
        port = _split(value).port
    except ValueError:
        port = None
    return f"{host}:{port}" if port else host


def classify(
    value: str,
    kind: Kind = "db",
    dev_hosts: Collection[str] = (),
    prod_hosts: Collection[str] = (),
) -> HostClass:
    """Class of a DB URL (`kind="db"`: local, neon, unknown) or a Langfuse base URL
    (`kind="langfuse"`: local, cloud, none for empty, unknown). Lookalike hosts are unknown."""
    host = host_of(value)
    if not host:
        return HostClass.NONE if kind == "langfuse" and not value.strip() else HostClass.UNKNOWN
    if host in LOOPBACK or host in dev_hosts:
        return HostClass.LOCAL
    prod = HostClass.NEON if kind == "db" else HostClass.CLOUD
    suffix = NEON_SUFFIX if kind == "db" else LANGFUSE_SUFFIX
    if host in prod_hosts or host.endswith(suffix):
        return prod
    return HostClass.UNKNOWN


def _allowlists(settings: Settings) -> EnvSettings:
    try:
        return settings.section("env", EnvSettings)
    except MissingConfig:
        return EnvSettings()


def check(settings: Settings, environ: Mapping[str, str]) -> EnvReport:
    """Classify the configured endpoints. Raises `EnvConfigError` when `[env]` lists a host in
    both `dev_hosts` and `prod_hosts`; every other problem is a refusal in the report."""
    return _classify_setup(settings, environ)


def _classify_setup(settings: Settings, environ: Mapping[str, str]) -> EnvReport:
    allow = _allowlists(settings)
    both = sorted(set(allow.dev_hosts) & set(allow.prod_hosts))
    if both:
        raise EnvConfigError(f"[env] lists a host in dev_hosts and prod_hosts: {', '.join(both)}")
    dev, prod = frozenset(allow.dev_hosts), frozenset(allow.prod_hosts)

    urls = {r: u for r, u in settings.runtime.db_urls.items() if u}
    db_classes = {r.value: classify(u, "db", dev, prod) for r, u in urls.items()}
    base = environ.get(LANGFUSE_VARS[0], "")
    keyed = all(environ.get(v) for v in LANGFUSE_VARS)
    langfuse = classify(base, "langfuse", dev, prod) if keyed else HostClass.NONE
    refusal = _refusal(db_classes, langfuse)
    env: Env | None = None
    if refusal is None:
        env = "prod" if HostClass.NEON in db_classes.values() else "dev"
    return EnvReport(
        env=env,
        profile=settings.runtime.profile,
        db_host=host_port(urls.get(DbRole.OWNER, "")),
        db_classes=db_classes,
        langfuse_host=host_port(base) if keyed else "",
        langfuse=langfuse,
        refusal=refusal,
    )


_ALLOWED_LANGFUSE = {
    HostClass.LOCAL: (HostClass.LOCAL, HostClass.NONE),
    HostClass.NEON: (HostClass.CLOUD,),
}


def _refusal(db: dict[str, HostClass], langfuse: HostClass) -> str | None:
    """Why this pairing is refused (classes only, never URLs), or None when it is allowed."""
    classes = set(db.values())
    if len(classes) > 1:
        return "database URLs disagree: " + ", ".join(f"{k}={v.value}" for k, v in db.items())
    db_class = next(iter(classes), HostClass.UNKNOWN)
    if db_class not in _ALLOWED_LANGFUSE:
        return "database host is unknown: add it to [env] dev_hosts or prod_hosts"
    if langfuse in _ALLOWED_LANGFUSE[db_class]:
        return None
    note = " (prod needs traces)" if langfuse is HostClass.NONE else ""
    return f"mixed setup: database is {db_class.value}, langfuse is {langfuse.value}{note}"


def current_env(settings: Settings, environ: Mapping[str, str]) -> Env:
    """`prod` or `dev` for the span tag; `dev` when the setup cannot be classified."""
    try:
        report = _classify_setup(settings, environ)
    except EnvConfigError:
        return "dev"
    return report.env or "dev"
