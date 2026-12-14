"""Fetch recording: the web half of `--replay` (the LLM cassette is the other half).

Tool results are part of the cassette key, so a replayed run must see exactly what the live
run saw, failures and refusals included. `RecordingFetcher` wraps a fetcher and logs every
`fetch` outcome; `ReplayFetcher` serves that log with no DNS, robots or HTTP. Bodies stay in the snapshot
store: the log holds snapshot metadata only, never page text.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from nychotels.settings import SourcesConfig
from nychotels.sources.fetcher import FetchResult
from nychotels.sources.ports import FetchPort
from nychotels.sources.snapshots import Snapshot, SnapshotStore

FETCH_LOG = "fetches.json"  # sits beside the cassette entries


class FetchEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: str  # as requested
    result: FetchResult


class FetchLog(BaseModel):
    model_config = ConfigDict(frozen=True)

    entries: list[FetchEntry]


class FetchMiss(LookupError):
    """Replay asked for a URL the recorded run never fetched."""


class RecordingFetcher:
    """Wraps a fetcher and remembers every outcome, in order."""

    def __init__(self, inner: FetchPort) -> None:
        self.inner = inner
        self.store = inner.store
        self.sources = inner.sources
        self.entries: list[FetchEntry] = []

    async def fetch(
        self, url: str, *, force: bool = False, run_id: uuid.UUID | None = None
    ) -> FetchResult:
        result = await self.inner.fetch(url, force=force, run_id=run_id)
        self.entries.append(FetchEntry(url=url, result=result))
        return result

    async def aclose(self) -> None:
        await self.inner.aclose()

    def save(self, directory: Path) -> None:
        log = FetchLog(entries=self.entries)
        (directory / FETCH_LOG).write_text(log.model_dump_json(indent=2) + "\n")


class ReplayFetcher:
    """Serves recorded outcomes: per URL in recorded order, the last one repeating.
    `adopt` registers each recorded snapshot in this (fresh) database as it is served;
    otherwise the database must already hold it. Builds no HTTP client: nothing here can
    touch the network."""

    def __init__(
        self,
        store: SnapshotStore,
        sources: SourcesConfig,
        directory: Path,
        *,
        adopt: bool = False,
    ) -> None:
        self.store = store
        self.sources = sources
        self.adopt = adopt
        self._adopted: dict[int, int] = {}  # recorded id -> local row
        log = FetchLog.model_validate_json((directory / FETCH_LOG).read_text())
        self._recorded: dict[str, list[FetchResult]] = {}
        for entry in log.entries:
            self._recorded.setdefault(entry.url, []).append(entry.result)

    async def aclose(self) -> None:
        return None

    async def fetch(
        self, url: str, *, force: bool = False, run_id: uuid.UUID | None = None
    ) -> FetchResult:
        queue = self._recorded.get(url)
        if not queue:
            raise FetchMiss(f"no recorded fetch for {url} (record again)")
        result = queue.pop(0) if len(queue) > 1 else queue[0]
        if not isinstance(result, Snapshot):
            return result
        if not self.adopt:
            self.store.get(result.id)  # fail loudly if the database no longer has it
            return result
        local = self._adopted.get(result.id)
        if local is None:
            local = self._adopted[result.id] = self.store.adopt(result, run_id).id
        # read back each time: the gate may have promoted the domain since
        return self.store.get(local).model_copy(
            update={"cached": result.cached, "injection_signals": result.injection_signals}
        )
