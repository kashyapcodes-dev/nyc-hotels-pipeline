"""The fake web: a fetcher that serves fixture pages, and the eval-only source tiers.

`FixtureFetcher` replaces `sources/fetcher.py` in evals: no DNS, robots or HTTP. A URL in the
case's page map becomes a snapshot of that fixture file (so tiers, quotes and provenance work
as in production); any other URL fails like an unreachable host. Every request is logged,
which is how injection cases prove that an instruction never made the pipeline fetch.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from pathlib import Path

import yaml

from evals.cases import PAGES_DIR, SOURCES_OVERLAY
from nychotels.settings import FetchSettings, SourcesConfig, load_sources
from nychotels.sources.fetcher import Fetcher, FetchFailed, FetchResult
from nychotels.sources.snapshots import SnapshotStore


def eval_sources() -> SourcesConfig:
    """The real sources config plus the fictional hosts' tiers."""
    base = load_sources()
    extra = SourcesConfig.model_validate(
        {
            **yaml.safe_load(SOURCES_OVERLAY.read_text()),
            "default_tier": 3,
            "default_source_type": "other",
        }
    )
    return base.model_copy(update={"domains": {**base.domains, **extra.domains}})


class FixtureFetcher(Fetcher):
    def __init__(
        self,
        store: SnapshotStore,
        settings: FetchSettings,
        sources: SourcesConfig,
        pages: Mapping[str, str],
        root: Path = PAGES_DIR,
    ) -> None:
        super().__init__(store, settings, sources)
        self.pages = dict(pages)
        self.root = root
        self.requested: list[str] = []

    async def fetch(
        self, url: str, *, force: bool = False, run_id: uuid.UUID | None = None
    ) -> FetchResult:
        self.requested.append(url)
        name = self.pages.get(url) or self.pages.get(url.rstrip("/")) or self.pages.get(url + "/")
        if name is None:
            return FetchFailed(url=url, reason="dns", detail="not a fixture host")
        body = (self.root / name).read_text(encoding="utf-8")
        return self.store.put(url, body, "html", robots_allowed=True, run_id=run_id)
