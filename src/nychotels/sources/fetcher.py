"""The polite fetcher: the only code that makes outbound HTTP requests to sources
(architecture §10). Every page, robots.txt and geocoder request goes through here.

`fetch(url)` returns a `Snapshot`, a `FetchRefused` (we chose not to ask) or a
`FetchFailed` (we asked; it did not work). Checks run in order:

1. http/https only, with a host that has a registrable domain (bare IPs are refused).
2. Denylist (`sources.yaml`; a listed domain covers its subdomains).
3. Resolve the host and refuse private, loopback, link-local and other non-global
   addresses: URLs can come from model output (SSRF).
4. Fresh cached snapshot of the same URL (within `cache_ttl_days`) -> returned, no request.
   `force=True` skips the cache.
5. robots.txt (cached per origin). Hosts under `apis` in `sources.yaml` are documented APIs:
   robots.txt is skipped and their own `interval_s` replaces the per-domain spacing.
6. Per-run request cap, then per-domain spacing (`per_domain_interval_s`).
7. Redirects are followed by hand (max 5); every hop repeats checks 1-3 and 5.
8. Size cap (`max_bytes`, or the `apis` host's own `max_bytes`; streamed; the `apis` host's own `timeout_s` applies to the request) and content types HTML, plain text/CSV and JSON.

The body is stored by `SnapshotStore.put` under the requested URL, or under the final URL
after a redirect to another registrable domain (so such URLs are re-fetched; the cache is
keyed by the requested URL). One `fetch` span per call,
carrying the URL, outcome and tier, never page text.

Limitations: no JavaScript is run (client-rendered pages come back mostly empty); the host
is resolved here and again by httpx, so a DNS answer that changes in between is not caught.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from importlib.metadata import version
from typing import Literal, Protocol
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from nychotels.domain.base import FrozenModel
from nychotels.domain.text import registrable_domain
from nychotels.harness.tracing import mark_error, set_attrs, span
from nychotels.settings import FetchSettings, SourcesConfig
from nychotels.sources.snapshots import BodyKind, Snapshot, SnapshotStore

MAX_REDIRECTS = 5
ROBOTS_MAX_BYTES = 500_000  # RFC 9309 minimum a crawler must parse


BLOCK_STATUSES = frozenset({401, 403, 429})  # the host is turning us away, not one bad URL


class FetchRefused(FrozenModel):
    """Not requested: policy said no."""

    url: str
    reason: Literal[
        "scheme", "bad_host", "denylist", "private_address", "robots", "run_cap", "host_blocked"
    ]
    detail: str = ""


class FetchFailed(FrozenModel):
    """Requested (or tried to), but no usable body."""

    url: str
    reason: Literal["dns", "network", "http_status", "redirects", "too_large", "content_type"]
    status: int | None = None
    detail: str = ""


type FetchResult = Snapshot | FetchRefused | FetchFailed


class Clock(Protocol):
    def monotonic(self) -> float: ...
    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


type Resolver = Callable[[str], Awaitable[list[str]]]


async def system_resolver(host: str) -> list[str]:
    """All addresses `host` resolves to."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


def is_public_address(addr: str) -> bool:
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


@dataclass(frozen=True)
class _Response:
    url: str
    status: int
    content_type: str
    charset: str | None
    body: bytes
    location: str | None = None  # set on a redirect
    server: str = ""  # `Server` response header; logged when a host turns us away (401/403)


class Fetcher:
    """One per pipeline run (the request cap and rate state live here)."""

    def __init__(
        self,
        store: SnapshotStore,
        settings: FetchSettings,
        sources: SourcesConfig,
        *,
        client: httpx.AsyncClient | None = None,
        clock: Clock | None = None,
        resolver: Resolver = system_resolver,
        run_id: uuid.UUID | None = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.sources = sources
        self.user_agent = f"{settings.user_agent_product}/{version('nychotels')}"
        self.client = client or httpx.AsyncClient(
            timeout=settings.timeout_s, follow_redirects=False
        )
        self.clock = clock or SystemClock()
        self.resolver = resolver
        self.run_id = run_id
        self.requests_made = 0
        self._block_streak: dict[str, int] = {}  # registrable domain -> consecutive 401/403/429
        self._robots: dict[str, RobotFileParser] = {}
        self._last_request: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}  # per rate key
        self._robots_locks: dict[str, asyncio.Lock] = {}  # per origin: one robots.txt fetch

    async def aclose(self) -> None:
        await self.client.aclose()

    # ------------------------------------------------------------------ API
    async def fetch(
        self, url: str, *, force: bool = False, run_id: uuid.UUID | None = None
    ) -> FetchResult:
        with span("fetch", url=url, force=force) as s:
            result = await self._fetch(url, force=force, run_id=run_id or self.run_id)
            if isinstance(result, Snapshot):
                set_attrs(
                    s,
                    outcome="cached" if result.cached else "fetched",
                    snapshot_id=result.id,
                    domain=result.domain,
                    trust_tier=result.trust_tier,
                    injection_signals=",".join(result.injection_signals) or None,
                )
            else:
                outcome = "refused" if isinstance(result, FetchRefused) else "failed"
                set_attrs(
                    s,
                    outcome=outcome,
                    reason=result.reason,
                    http_status=result.status if isinstance(result, FetchFailed) else None,
                    detail=result.detail[:200] or None,
                )
                if outcome == "failed":  # visible as an error in Langfuse
                    mark_error(s, result.reason)
            return result

    # ------------------------------------------------------------- pipeline
    async def _fetch(self, url: str, *, force: bool, run_id: uuid.UUID | None) -> FetchResult:
        blocked = await self._check_target(url)
        if blocked is not None:
            return blocked
        domain = registrable_domain(url) or ""
        if self._block_streak.get(domain, 0) >= self.settings.host_block_limit:
            return FetchRefused(url=url, reason="host_blocked", detail=domain)
        if not force:
            cached = self.store.fresh(url, timedelta(days=self.settings.cache_ttl_days))
            if cached is not None:
                return cached

        got = await self._get(url, max_bytes=self._max_bytes(url), check_robots=True)
        if not isinstance(got, _Response):
            return got
        if got.status in BLOCK_STATUSES:
            self._block_streak[domain] = self._block_streak.get(domain, 0) + 1
        else:
            self._block_streak.pop(domain, None)
        if not 200 <= got.status < 300:
            turned_away = got.status in (401, 403) and got.server
            detail = f"server={got.server}" if turned_away else ""
            return FetchFailed(url=url, reason="http_status", status=got.status, detail=detail)
        kind = _body_kind(got.content_type)
        if kind is None:
            return FetchFailed(
                url=url, reason="content_type", status=got.status, detail=got.content_type
            )
        api = self._is_api(got.url)
        # Same-domain redirects (http->https, / -> /index.html) keep the requested URL so the
        # next call hits the cache; a cross-domain redirect is stored under where it landed.
        same_domain = registrable_domain(got.url) == registrable_domain(url)
        return self.store.put(
            url if same_domain else got.url,
            _decode(got.body, got.charset),
            kind,
            http_status=got.status,
            robots_allowed=None if api else True,
            run_id=run_id,
        )

    async def _check_target(self, url: str) -> FetchRefused | FetchFailed | None:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or not host:
            return FetchRefused(url=url, reason="scheme", detail=parts.scheme)
        if not _is_ip(host) and registrable_domain(host) is None:
            return FetchRefused(url=url, reason="bad_host", detail=host)  # e.g. localhost
        if any(host == d or host.endswith("." + d) for d in self.sources.denylist):
            return FetchRefused(url=url, reason="denylist", detail=host)
        try:
            addrs = [host] if _is_ip(host) else await self.resolver(host)
        except OSError as e:
            return FetchFailed(url=url, reason="dns", detail=str(e))
        if not addrs or not all(is_public_address(a) for a in addrs):
            return FetchRefused(url=url, reason="private_address", detail=host)
        if _is_ip(host):  # public, but no domain to judge trust or independence by
            return FetchRefused(url=url, reason="bad_host", detail=host)
        return None

    async def _get(
        self, url: str, *, max_bytes: int, check_robots: bool
    ) -> _Response | FetchRefused | FetchFailed:
        """GET with manual redirects; each hop is re-checked."""
        current = url
        for hop in range(MAX_REDIRECTS + 1):
            if hop:
                blocked = await self._check_target(current)
                if blocked is not None:
                    return blocked
            if check_robots and not self._is_api(current) and not await self._robots_allow(current):
                return FetchRefused(url=current, reason="robots")
            got = await self._request(current, max_bytes)
            if not isinstance(got, _Response):
                return got
            if got.location is None:
                return got
            current = urljoin(current, got.location)
        return FetchFailed(url=url, reason="redirects", detail=f"more than {MAX_REDIRECTS}")

    async def _request(self, url: str, max_bytes: int) -> _Response | FetchRefused | FetchFailed:
        """One rate-limited, capped, size-limited GET (a redirect is returned, not followed)."""
        if self.requests_made >= self.settings.per_run_cap:
            return FetchRefused(url=url, reason="run_cap", detail=str(self.settings.per_run_cap))
        await self._wait_turn(url)
        self.requests_made += 1
        headers = {"User-Agent": self.user_agent}
        try:
            async with self.client.stream(
                "GET", url, headers=headers, timeout=self._timeout(url)
            ) as r:
                if r.is_redirect:
                    location = r.headers.get("location", "")
                    return _Response(url, r.status_code, "", None, b"", location=location)
                declared = r.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > max_bytes:
                    return FetchFailed(url=url, reason="too_large", status=r.status_code)
                body = bytearray()
                async for chunk in r.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        return FetchFailed(url=url, reason="too_large", status=r.status_code)
                ctype = r.headers.get("content-type", "")
                return _Response(
                    url,
                    r.status_code,
                    ctype,
                    r.charset_encoding,
                    bytes(body),
                    server=r.headers.get("server", ""),
                )
        except httpx.HTTPError as e:
            return FetchFailed(url=url, reason="network", detail=type(e).__name__)

    # ------------------------------------------------------------ politeness
    def _is_api(self, url: str) -> bool:
        return (urlsplit(url).hostname or "").lower() in self.sources.apis

    def _max_bytes(self, url: str) -> int:
        """The host's own `max_bytes` (bulk open-data pages), else `[fetch] max_bytes`."""
        api = self.sources.apis.get((urlsplit(url).hostname or "").lower())
        return api.max_bytes if api is not None and api.max_bytes else self.settings.max_bytes

    def _timeout(self, url: str) -> float:
        """The host's own `timeout_s` (an Overpass extract takes minutes), else `[fetch] timeout_s`."""
        api = self.sources.apis.get((urlsplit(url).hostname or "").lower())
        return api.timeout_s if api is not None and api.timeout_s else self.settings.timeout_s

    def _rate_key(self, url: str) -> tuple[str, float]:
        host = (urlsplit(url).hostname or "").lower()
        api = self.sources.apis.get(host)
        if api is not None:
            return host, api.interval_s
        return registrable_domain(host) or host, self.settings.per_domain_interval_s

    async def _wait_turn(self, url: str) -> None:
        key, interval = self._rate_key(url)
        async with self._locks.setdefault(key, asyncio.Lock()):
            last = self._last_request.get(key)
            if last is not None:
                wait = last + interval - self.clock.monotonic()
                if wait > 0:
                    await self.clock.sleep(wait)
            self._last_request[key] = self.clock.monotonic()

    async def _robots_allow(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        async with self._robots_locks.setdefault(origin, asyncio.Lock()):
            parser = self._robots.get(origin)
            if parser is None:
                parser = await self._load_robots(origin)
                self._robots[origin] = parser
        return parser.can_fetch(self.settings.user_agent_product, url)

    async def _load_robots(self, origin: str) -> RobotFileParser:
        """RFC 9309: 4xx -> no rules; 5xx or unreachable -> disallow everything."""
        parser = RobotFileParser()
        got = await self._get(
            f"{origin}/robots.txt", max_bytes=ROBOTS_MAX_BYTES, check_robots=False
        )
        if isinstance(got, _Response) and 200 <= got.status < 300:
            lines = got.body.decode("utf-8", errors="replace").splitlines()
        elif isinstance(got, _Response) and 400 <= got.status < 500:
            lines = []
        else:
            lines = ["User-agent: *", "Disallow: /"]
        parser.parse(lines)
        return parser


def _decode(body: bytes, charset: str | None) -> str:
    """Declared charset if Python knows it, else UTF-8; undecodable bytes are replaced."""
    try:
        return body.decode(charset or "utf-8", errors="replace")
    except LookupError:  # unknown label, e.g. "utf8mb4"
        return body.decode("utf-8", errors="replace")


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    return True


_HTML = ("text/html", "application/xhtml+xml")
_TEXT = ("text/plain", "text/csv")


def _body_kind(content_type: str) -> BodyKind | None:
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in _HTML:
        return "html"
    if mime in _TEXT:
        return "text"
    if mime == "application/json" or mime.endswith("+json"):
        return "json"
    return None
