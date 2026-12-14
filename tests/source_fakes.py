"""Fakes for sources tests: clock, DNS, a fetcher wired to a tmp snapshot dir. No network:
HTTP is mocked with respx; DNS answers come from a table."""

from __future__ import annotations

from pathlib import Path

import httpx
from sqlalchemy import Connection

from nychotels.settings import FetchSettings, SourcesConfig, load_settings, load_sources
from nychotels.sources.fetcher import Fetcher
from nychotels.sources.snapshots import SnapshotStore

PUBLIC_IP = "93.184.215.14"
DNS: dict[str, list[str]] = {
    "intranet-test.com": ["10.0.0.5"],
    "loop-test.com": ["127.0.0.1"],
    "linklocal-test.com": ["169.254.169.254"],
    "mixed-test.com": [PUBLIC_IP, "192.168.1.1"],
}


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


async def fake_resolver(host: str) -> list[str]:
    return DNS.get(host, [PUBLIC_IP])


def make_fetcher(
    db: Connection,
    tmp_path: Path,
    *,
    clock: FakeClock | None = None,
    sources: SourcesConfig | None = None,
    fetch: FetchSettings | None = None,
) -> Fetcher:
    sources = sources or load_sources()
    store = SnapshotStore(db, sources, base_dir=tmp_path)
    return Fetcher(
        store,
        fetch or load_settings().fetch,
        sources,
        client=httpx.AsyncClient(),
        clock=clock or FakeClock(),
        resolver=fake_resolver,
    )
