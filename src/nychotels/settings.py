"""Settings loader: config/settings.toml + config/*.yaml -> frozen pydantic models.

A project that depends on this package keeps only its own sections in its `config/`; they
overlay the package's files.

Precedence: file values, then the profile file `config/settings.<name>.toml` named by
`NYCHOTELS_PROFILE` (merged key by key), then `NYCHOTELS__<SECTION>__<KEY>` env overrides (values
parsed as TOML scalars), plus the named env vars for connections and URLs. Secrets
(ANTHROPIC_API_KEY, Langfuse keys, CHAT_IP_SALT via `chat_ip_salt()`) are read where used,
never stored here. `load_env_file` fills
`os.environ` from the repo-root dotenv file at process start.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, Self, TypeVar
from urllib.parse import urlsplit

import yaml
from pydantic import Field, field_validator, model_validator

from nychotels.domain.base import StrictFrozenModel
from nychotels.domain.brands import BrandCatalog, BrandEntry
from nychotels.domain.models import SourceType
from nychotels.domain.places import PlacesConfig
from nychotels.domain.roles import DbRole, ModelRole, required_model_roles
from nychotels.domain.routing import RoutingConfig, is_loopback_url
from nychotels.domain.taxes import TaxRule, parse_tax_rules
from nychotels.paths import PACKAGE_ROOT, PROJECT_ROOT

DEFAULT_CONFIG_DIR = PROJECT_ROOT / "config"
DEFAULT_ENV_FILE = PROJECT_ROOT / ".env"
TAX_RULES_FILE = (
    DEFAULT_CONFIG_DIR
    if (DEFAULT_CONFIG_DIR / "tax_rules.yaml").is_file()
    else PACKAGE_ROOT / "config"
) / "tax_rules.yaml"
DEFAULT_DATABASE_URL = "postgresql+psycopg://hotels:hotels@localhost:5433/hotels"
__all__ = ["DbRole", "ModelRole"]  # re-exported: the role enums live in domain/roles.py
ENV_PREFIX = "NYCHOTELS__"
PROFILE_VAR = "NYCHOTELS_PROFILE"
ENV_FILE_VAR = "NYCHOTELS_ENV_FILE"


class ModelSettings(StrictFrozenModel):
    model: str
    effort: Literal["low", "medium", "high", "xhigh", "max"]
    max_tokens: int = Field(gt=0)
    # Send `fallbacks="default"` (server-side re-run of a refusal). False for models without it.
    server_fallback: bool = True


class ScoringSettings(StrictFrozenModel):
    scoring_version: str
    tier_confidence: dict[int, float]
    extra_domain_bonus: float = Field(ge=0)
    confidence_cap: float = Field(gt=0, le=1)
    conflicted: float = Field(ge=0, le=1)
    insufficient_tier1: float = Field(ge=0, le=1)
    insufficient_other: float = Field(ge=0, le=1)
    system_cross_check: float = Field(ge=0, le=1)
    human: float = Field(ge=0, le=1)
    stale_multiplier: float = Field(ge=0, le=1)
    syndication_min_words: int = Field(ge=1)
    # Spec 15 authority-of-record rule: agency domains that may vouch for their own record.
    authority_domains: tuple[str, ...] = ("cityofnewyork.us",)

    @model_validator(mode="after")
    def _all_tiers(self) -> Self:
        if set(self.tier_confidence) != {1, 2, 3}:
            raise ValueError("tier_confidence needs exactly tiers 1, 2, 3")
        return self


class FetchSettings(StrictFrozenModel):
    user_agent_product: str
    per_domain_interval_s: float = Field(gt=0)
    per_run_cap: int = Field(gt=0)
    max_bytes: int = Field(gt=0)
    timeout_s: float = Field(gt=0)
    cache_ttl_days: int = Field(gt=0)
    host_block_limit: int = Field(
        default=2, gt=0
    )  # consecutive 401/403/429 before a host is skipped for the run


class BudgetSettings(StrictFrozenModel):
    run_usd: float = Field(gt=0)


class BatchSettings(StrictFrozenModel):
    """Spec 23: spend caps for `hotels run --batch`."""

    batch_usd: float = Field(gt=0)
    total_usd: float = Field(gt=0)


class RetrySettings(StrictFrozenModel):
    attempts: int = Field(ge=1)
    base_delay_s: float = Field(ge=0)
    max_delay_s: float = Field(ge=0)
    attempt_timeout_s: float = Field(gt=0)


class HarnessSettings(StrictFrozenModel):
    untrusted_max_chars: int = Field(gt=0)
    retry: RetrySettings
    # claude-cli backend only: trace each `claude -p` child to the Langfuse in the process env
    # (LANGFUSE_*) via the Langfuse Claude plugin. Child prompts include fetched page text, so
    # the Langfuse must be a machine you trust with it. Off by default.
    child_tracing: bool = False


class RefreshSettings(StrictFrozenModel):
    """Spec 13: accepted claims expiring within `window_days` are re-checked."""

    window_days: int = Field(gt=0)


class ReviewSettings(StrictFrozenModel):
    """Spec 18: editorial review aspects. `max_pages` covered pages per hotel; the aspects pass
    runs again after `ttl_days`; observations older than `window_days` are not counted."""

    max_pages: int = Field(default=8, gt=0)
    ttl_days: int = Field(default=180, gt=0)
    window_days: int = Field(default=730, gt=0)


class PlacesSettings(StrictFrozenModel):
    """Spec 15: age limits of the downloaded open-data snapshots (days)."""

    snapshot_max_age_days: int = Field(default=80, gt=0)
    snapshot_stale_days: int = Field(default=120, gt=0)


class RoutingSettings(StrictFrozenModel):
    """Spec 16: local engine endpoints. Loopback only (they are not third-party fetches)."""

    otp_base_url: str = "http://127.0.0.1:8080"
    osrm_base_url: str = "http://127.0.0.1:5000"
    timeout_s: float = Field(default=30.0, gt=0)

    @model_validator(mode="after")
    def _loopback(self) -> Self:
        for url in (self.otp_base_url, self.osrm_base_url):
            if not is_loopback_url(url):
                raise ValueError(f"routing base URL must be loopback, got {url}")
        return self


class RateLimitSettings(StrictFrozenModel):
    """Spec 20: `[chat.rate_limit]`, a fixed window per IP hash."""

    window_s: int = Field(gt=0)
    max_requests: int = Field(gt=0)


class ChatSettings(StrictFrozenModel):
    """Specs 19 and 20: the chat API (`[chat]`, an optional feature section). The spec 20 fields
    have no defaults: a missing or invalid section keeps the API from starting."""

    search_limit: int = Field(default=8, gt=0)  # hotels per `search_hotels` call
    max_tool_calls: int = Field(default=6, gt=0)  # tool calls per turn
    history_messages: int = Field(default=12, ge=0)  # earlier messages sent to the model
    max_message_chars: int = Field(default=1000, gt=0)
    retention_days: int = Field(default=30, gt=0)  # `hotels chat purge`
    enabled: bool  # kill switch: NYCHOTELS__CHAT__ENABLED=false
    daily_usd: float = Field(gt=0)  # global spend per UTC day
    conversation_usd: float = Field(gt=0)
    turn_cap: int = Field(gt=0)  # user messages per conversation
    max_reply_chars: int = Field(gt=0)
    canary: str = Field(pattern=r"^CANARY-[0-9a-f]{16}$")  # in the system prompt; leak check
    rate_limit: RateLimitSettings
    # Spec 21: browser access. Exact origins (no `*`); empty is allowed here but `hotels chat
    # serve` refuses to start on it. The site key is public (Cloudflare's always-pass test key).
    allowed_origins: list[str] = []
    turnstile_site_key: str = "1x00000000000000000000AA"

    @field_validator("allowed_origins")
    @classmethod
    def _exact_origins(cls, origins: list[str]) -> list[str]:
        for o in origins:
            if parse_origin(o) is None:
                raise ValueError(f"allowed_origins: {o!r} is not an exact http(s) origin")
        return origins


class EnvSettings(StrictFrozenModel):
    """Spec 24: `[env]`, exact hostnames or IPs that extend the built-in DB/Langfuse host rules
    (`env_check.py`). A host in both lists is a config error."""

    dev_hosts: list[str] = []
    prod_hosts: list[str] = []


class RetroSettings(StrictFrozenModel):
    """Spec 22: `[retro]`, an optional feature section."""

    min_count: int = Field(default=3, ge=1)
    cost_outlier_x: float = Field(default=3, gt=1)
    budget_usd: float = Field(default=1.0, gt=0)


def parse_origin(value: str) -> str | None:
    """The origin (`scheme://host[:port]`) when `value` is exactly one, else None: no path, query,
    fragment, credentials or wildcard (spec 21: CORS and the site's CSP use exact origins)."""
    try:
        u = urlsplit(value)
        port = u.port
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not u.hostname or "*" in value:
        return None
    if u.username or u.password or u.path or u.query or u.fragment:
        return None
    return value if value == f"{u.scheme}://{u.netloc}" and (port is None or port > 0) else None


class SiteSettings(StrictFrozenModel):
    """Spec 28: `[site]`. `tile_url` is the map's raster tile template; its origin goes into the
    home page's CSP `img-src`, so it must be an https URL with `{z}`, `{x}` and `{y}`."""

    tile_url: str = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"

    @field_validator("tile_url")
    @classmethod
    def _tile_template(cls, url: str) -> str:
        u = urlsplit(url)
        if (
            u.scheme != "https"
            or parse_origin(f"{u.scheme}://{u.netloc}") is None
            or any(c in u.netloc for c in "{}; ")
            or not all(k in u.path for k in ("{z}", "{x}", "{y}"))
        ):
            raise ValueError(f"tile_url: {url!r} is not an https tile template")
        return url


class TokenPrices(StrictFrozenModel):
    """USD per million tokens."""

    input: float = Field(ge=0)
    output: float = Field(ge=0)
    cache_read: float = Field(ge=0)
    cache_write: float = Field(ge=0)
    web_search_per_1k: float = Field(default=10.0, ge=0)  # server web search, per 1000


class RuntimeSettings(StrictFrozenModel):
    """Connections and URLs from named env vars."""

    # one URL per login; the owner defaults to the local dev database, the others are unset
    # until their env var is
    db_urls: dict[DbRole, str] = {DbRole.OWNER: DEFAULT_DATABASE_URL}
    langfuse_public_base_url: str | None = None
    reviewer_id: str | None = None
    profile: str | None = None

    def db_url(self, role: DbRole) -> str:
        """The URL of a database login; raises `MissingConfig` when its env var is not set."""
        try:
            return self.db_urls[role]
        except KeyError:
            raise MissingConfig(f"{_DB_ENV[role]} is not set") from None


class MissingConfig(LookupError):
    """A setting a command needs is absent (an optional feature section, role binding or URL)."""


_T = TypeVar("_T", bound=StrictFrozenModel)

# Optional per-feature sections: top-level name -> its model. A section listed here may be absent
# from settings.toml and is validated only where used (`Settings.section`); every other unknown
# top-level table is still rejected. A feature spec registers its section here.
FEATURE_SECTIONS: dict[str, type[StrictFrozenModel]] = {
    "chat": ChatSettings,
    "retro": RetroSettings,
    "env": EnvSettings,
}


class Settings(StrictFrozenModel):
    models: dict[ModelRole, ModelSettings]
    scoring: ScoringSettings
    fetch: FetchSettings
    budgets: BudgetSettings
    batches: BatchSettings
    harness: HarnessSettings
    pricing: dict[str, TokenPrices]
    refresh: RefreshSettings
    places: PlacesSettings = PlacesSettings()
    reviews: ReviewSettings = ReviewSettings()
    routing: RoutingSettings = RoutingSettings()
    site: SiteSettings = SiteSettings()
    runtime: RuntimeSettings = RuntimeSettings()
    # raw tables of the optional feature sections present in the files (see FEATURE_SECTIONS)
    features: dict[str, dict[str, Any]] = {}

    def model_settings(self, role: ModelRole) -> ModelSettings:
        """The model binding of `role`; `MissingConfig` when an optional feature's is unbound."""
        try:
            return self.models[role]
        except KeyError:
            raise MissingConfig(f"[models.{role.value}] is not set") from None

    def section(self, name: str, model: type[_T]) -> _T:
        """An optional feature section validated as `model`; `MissingConfig` when absent."""
        if name not in self.features:
            raise MissingConfig(f"[{name}] section is not set")
        return model.model_validate(self.features[name])

    @model_validator(mode="after")
    def _complete(self) -> Self:
        missing = required_model_roles() - set(self.models)
        if missing:
            raise ValueError(f"[models.*] missing roles: {sorted(missing)}")
        unpriced = {m.model for m in self.models.values()} - set(self.pricing)
        if unpriced:
            raise ValueError(f"[pricing] missing models: {sorted(unpriced)}")
        return self


class NeighborhoodConfig(StrictFrozenModel):
    slug: str
    name: str
    active: bool
    nta_names: list[str] = Field(min_length=1)


class DomainRule(StrictFrozenModel):
    source_type: SourceType
    tier: int = Field(ge=1, le=3)


class ApiRule(StrictFrozenModel):
    """A documented API host: its own request spacing applies instead of robots.txt."""

    interval_s: float = Field(gt=0)
    max_bytes: int | None = Field(default=None, gt=0)  # replaces [fetch] max_bytes for this host
    timeout_s: float | None = Field(default=None, gt=0)  # replaces [fetch] timeout_s (slow queries)


class SourcesConfig(StrictFrozenModel):
    default_tier: int = Field(ge=1, le=3)
    default_source_type: SourceType
    domains: dict[str, DomainRule]
    apis: dict[str, ApiRule] = {}
    denylist: list[str] = []
    never_official: list[str] = []  # the gate never promotes these (architecture §6)
    # guest-review platforms (spec 18): their terms forbid scraping, so the review scout never
    # fetches them (a per-agent refusal; the platforms stay usable as OTA fact evidence)
    guest_review_domains: list[str] = []
    # brand official domains merged in from brands.yaml (spec 13): domain -> brand name
    brand_domains: dict[str, str] = {}


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #

_DB_ENV = {
    DbRole.OWNER: "DATABASE_URL",
    DbRole.WEB: "DATABASE_URL_WEB",
    DbRole.CHAT: "DATABASE_URL_CHAT",  # spec 19: the app_chat login
}
CHAT_IP_SALT_VAR = "CHAT_IP_SALT"
TURNSTILE_SECRET_VAR = "TURNSTILE_SECRET_KEY"
_NAMED_ENV = {
    "LANGFUSE_PUBLIC_BASE_URL": "langfuse_public_base_url",
    "REVIEWER_ID": "reviewer_id",
}
_ENV_ALIASES = {"REVIEW_ID": "REVIEWER_ID"}  # alias -> canonical name; canonical wins


def _parse_scalar(raw: str) -> Any:
    try:
        return tomllib.loads(f"v = {raw}")["v"]
    except tomllib.TOMLDecodeError:
        return raw


def _apply_overrides(data: dict[str, Any], environ: Mapping[str, str]) -> None:
    for key, raw in environ.items():
        if not key.startswith(ENV_PREFIX):
            continue
        path = key.removeprefix(ENV_PREFIX).lower().split("__")
        node = data
        for part in path[:-1]:
            node = node.setdefault(part, {})
        node[path[-1]] = _parse_scalar(raw)


def _merge(base: dict[str, Any], over: Mapping[str, Any]) -> None:
    """Overlay `over` onto `base`, table by table."""
    for key, value in over.items():
        current = base.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            _merge(current, value)
        else:
            base[key] = value


def read_env_file(path: Path) -> dict[str, str]:
    """`KEY=VALUE` lines of a dotenv file; blank lines, `#` comments and `export ` ignored."""
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def load_env_file(path: Path | None = None) -> None:
    """Copy the repo-root `.env` into `os.environ` at process start; already-set vars win.

    Entry points (CLI, review app factory) call this once so every reader of `os.environ`
    (settings, Anthropic SDK, tracing) sees the same values. `NYCHOTELS_ENV_FILE` names another
    file; set to "" it turns loading off (the test suite does).
    """
    if path is None:
        raw = os.environ.get(ENV_FILE_VAR, str(DEFAULT_ENV_FILE))
        if not raw:
            return
        path = Path(raw)
    for key, value in read_env_file(path).items():
        os.environ.setdefault(key, value)


def _config_layers() -> list[Path]:
    """The package's config directory, then the home's when a consuming project has its own."""
    return list(dict.fromkeys([PACKAGE_ROOT / "config", DEFAULT_CONFIG_DIR]))


def _read_layers(dirs: list[Path], name: str) -> dict[str, Any]:
    """File `name` of each directory that has it, merged in order; at least one must have it."""
    found = [d / name for d in dirs if (d / name).is_file()]
    data: dict[str, Any] = {}
    for path in found or [dirs[-1] / name]:  # none: let `open` raise for the home's file
        with path.open("rb") as f:
            _merge(data, tomllib.load(f))
    return data


def load_settings(
    config_dir: Path | None = None, environ: Mapping[str, str] | None = None
) -> Settings:
    named = config_dir or os.environ.get("NYCHOTELS_CONFIG_DIR")
    # a named directory is used alone; else the home's files overlay the package's
    dirs = [Path(named)] if named else _config_layers()
    environ = {**(os.environ if environ is None else environ)}
    for alias, var in _ENV_ALIASES.items():
        if not environ.get(var) and environ.get(alias):
            environ[var] = environ[alias]
    data = _read_layers(dirs, "settings.toml")
    profile = environ.get(PROFILE_VAR) or None
    if profile is not None:
        _merge(data, _read_layers(dirs, f"settings.{profile}.toml"))
    _apply_overrides(data, environ)
    env = {field: environ[var] for var, field in _NAMED_ENV.items() if environ.get(var)}
    db_urls = {DbRole.OWNER.value: DEFAULT_DATABASE_URL} | {
        role.value: environ[var] for role, var in _DB_ENV.items() if environ.get(var)
    }
    data["runtime"] = {**data.get("runtime", {}), **env, "db_urls": db_urls, "profile": profile}
    data["features"] = {k: data.pop(k) for k in list(data) if k in FEATURE_SECTIONS}
    return Settings.model_validate(data)


def turnstile_secret(environ: Mapping[str, str] | None = None) -> str | None:
    """Spec 21: the Turnstile secret (env `TURNSTILE_SECRET_KEY`); read where used, never kept on
    `Settings`; None when unset or empty."""
    return (os.environ if environ is None else environ).get(TURNSTILE_SECRET_VAR) or None


def chat_ip_salt(environ: Mapping[str, str] | None = None) -> str | None:
    """Spec 19: the secret salt of `chat.conversations.client_hash` (env `CHAT_IP_SALT`). A secret,
    so it is read where used and never kept on `Settings`; None when unset or empty."""
    return (os.environ if environ is None else environ).get(CHAT_IP_SALT_VAR) or None


def _reference_file(name: str, config_dir: Path | None) -> Path:
    """A reference YAML: in `config_dir` when one is given; else the home's own copy when it has
    one, else the package's."""
    if config_dir is not None:
        return config_dir / name
    own = DEFAULT_CONFIG_DIR / name
    return own if own.is_file() else PACKAGE_ROOT / "config" / name


def load_neighborhoods(config_dir: Path | None = None) -> list[NeighborhoodConfig]:
    path = _reference_file("neighborhoods.yaml", config_dir)
    raw = yaml.safe_load(path.read_text())
    return [NeighborhoodConfig.model_validate(item) for item in raw]


def load_brands(config_dir: Path | None = None) -> BrandCatalog:
    """`config/brands.yaml` (spec 13), validated: unique names and aliases after
    normalization, parents that exist, registrable domains."""
    path = _reference_file("brands.yaml", config_dir)
    raw = yaml.safe_load(path.read_text())
    return BrandCatalog(BrandEntry.model_validate(item) for item in raw)


def load_places(config_dir: Path | None = None) -> PlacesConfig:
    """`config/places.yaml` (spec 15), validated."""
    path = _reference_file("places.yaml", config_dir)
    return PlacesConfig.model_validate(yaml.safe_load(path.read_text()))


def load_routing(config_dir: Path | None = None) -> RoutingConfig:
    """`config/routing.yaml` (spec 16), validated."""
    path = _reference_file("routing.yaml", config_dir)
    return RoutingConfig.model_validate(yaml.safe_load(path.read_text()))


_NOT_OFFICIAL_TYPES = {SourceType.OTA, SourceType.NEWS, SourceType.MAP_PROVIDER}


def with_brand_domains(sources: SourcesConfig, brands: BrandCatalog) -> SourcesConfig:
    """Each brand official domain becomes an `official_site`, tier 1 (spec 13). Fails when a
    brand domain is on `never_official`, or is already listed in sources.yaml (a domain
    belongs to one file; the OTA, news and map-provider lists live there)."""
    domains = dict(sources.domains)
    for domain, brand in brands.domains().items():
        if domain in sources.never_official:
            raise ValueError(f"brand domain {domain} ({brand}) is on never_official")
        rule = sources.domains.get(domain)
        if rule is not None:
            kind = "an OTA/news/map" if rule.source_type in _NOT_OFFICIAL_TYPES else "a"
            raise ValueError(
                f"brand domain {domain} ({brand}) is also {kind} domain in sources.yaml"
            )
        domains[domain] = DomainRule(source_type=SourceType.OFFICIAL_SITE, tier=1)
    return sources.model_copy(update={"domains": domains, "brand_domains": brands.domains()})


def load_sources(config_dir: Path | None = None) -> SourcesConfig:
    """sources.yaml plus the brand official domains of brands.yaml in the same directory."""
    sources = SourcesConfig.model_validate(
        yaml.safe_load(_reference_file("sources.yaml", config_dir).read_text())
    )
    if not _reference_file("brands.yaml", config_dir).is_file():
        return sources
    return with_brand_domains(sources, load_brands(config_dir))


def load_tax_rules(path: Path = TAX_RULES_FILE) -> list[TaxRule]:
    """`config/tax_rules.yaml` (spec 17), validated (raises pydantic.ValidationError when bad)."""
    return parse_tax_rules(yaml.safe_load(path.read_text(encoding="utf-8")))
