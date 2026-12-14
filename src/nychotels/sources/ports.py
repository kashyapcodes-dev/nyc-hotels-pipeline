"""Narrow interfaces over the fetcher and the snapshot store.

Code that only needs one capability types against these instead of the concrete classes:
`SnapshotReader` for reading stored bodies (agents, claim checks), `FetchPort` for anything
that can fetch a URL. `Fetcher`, `RecordingFetcher` and `ReplayFetcher` all satisfy
`FetchPort` structurally, so replay can stand in for the real fetcher without a network stack.
`FetchPort.store` stays the concrete `SnapshotStore` on purpose: the writers (`put_file`, places
`find_snapshots` / `load_places`) need it. Read-only code receives a `SnapshotReader` instead.
"""

from __future__ import annotations

import uuid
from typing import Protocol

from nychotels.settings import SourcesConfig
from nychotels.sources.fetcher import FetchResult
from nychotels.sources.snapshots import Snapshot, SnapshotStore


class SnapshotReader(Protocol):
    """Read side of the snapshot store. Bodies are private: never logged or published."""

    def get(self, snapshot_id: int) -> Snapshot: ...

    def raw(self, snapshot_id: int) -> str: ...

    def text(self, snapshot_id: int) -> str: ...


class FetchPort(Protocol):
    """What the pipeline needs from a fetcher: fetch, close, and the store/config it writes to."""

    store: SnapshotStore
    sources: SourcesConfig

    async def fetch(
        self, url: str, *, force: bool = False, run_id: uuid.UUID | None = None
    ) -> FetchResult: ...

    async def aclose(self) -> None: ...
