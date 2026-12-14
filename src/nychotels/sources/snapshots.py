"""Snapshot store: the provenance half of every claim (architecture §6, §10).

`put` records one retrieved body: an `evidence.sources` row (url, registrable domain,
source_type, trust_tier) and an `evidence.snapshots` row (content_hash, storage_uri,
robots_allowed, fetched_by_run_id). Bodies are written content-addressed under
`var/snapshots/` and never leave `var/`.

Tiers come from `config/sources.yaml` only; callers pass no tier hints. The one exception is
a domain the gate has already promoted to an official site (`store/publication.py`, which only
`pipeline/gate.py` imports); it is then tier 1. A reviewer's statement (`put_human`) is a
`human` source, tier 1, on `reviewer.local`.

`text(snapshot_id)` is the text a quote must appear in (`domain.text.quote_in_text`):
sanitized text for HTML, the body itself for text and JSON.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Connection

from nychotels.domain.models import SourceType
from nychotels.domain.text import registrable_domain
from nychotels.paths import PROJECT_ROOT
from nychotels.settings import SourcesConfig
from nychotels.sources.injection import injection_signals
from nychotels.sources.sanitize import html_to_text
from nychotels.store.evidence_repo import SnapshotRepo, SnapshotRow, SourceRepo, SourceRow

SNAPSHOT_DIR = Path("var") / "snapshots"
HUMAN_URL_PREFIX = "reviewer:"
HUMAN_DOMAIN = "reviewer.local"

type BodyKind = Literal["html", "text", "json"]
_EXT: dict[BodyKind, str] = {"html": ".html", "text": ".txt", "json": ".json"}
_KIND_BY_EXT: dict[str, BodyKind] = {ext: kind for kind, ext in _EXT.items()}


class Snapshot(BaseModel):
    """A stored snapshot as the rest of the pipeline sees it (no body)."""

    model_config = ConfigDict(frozen=True)

    id: int
    url: str
    domain: str
    source_type: SourceType
    trust_tier: int
    retrieved_at: datetime
    content_hash: str
    robots_allowed: bool | None
    cached: bool = False
    injection_signals: tuple[str, ...] = ()


class SnapshotStore:
    """Takes an open Connection; the caller owns the transaction."""

    def __init__(
        self, conn: Connection, sources: SourcesConfig, base_dir: Path = PROJECT_ROOT
    ) -> None:
        self.sources = SourceRepo(conn)
        self.snapshots = SnapshotRepo(conn)
        self.config = sources
        self.base_dir = base_dir

    # ----------------------------------------------------------------- write
    def put(
        self,
        url: str,
        body: str,
        kind: BodyKind,
        *,
        http_status: int | None = 200,
        robots_allowed: bool | None,
        run_id: uuid.UUID | None = None,
    ) -> Snapshot:
        """Store a retrieved body and record it. `robots_allowed` is None when robots.txt
        did not apply (documented API, vendored file)."""
        source = self.sources.get_by_url(url) or self._new_source(url)
        row = self._store_body(
            source,
            body,
            kind,
            http_status=http_status,
            robots_allowed=robots_allowed,
            run_id=run_id,
        )
        return _snapshot(row, signals=injection_signals(body))

    def adopt(self, recorded: Snapshot, run_id: uuid.UUID | None = None) -> Snapshot:
        """Register a snapshot another database recorded, from its stored body
        (`run --replay` on a throwaway database)."""
        folder = self.base_dir / SNAPSHOT_DIR / recorded.content_hash[:2]
        for ext, kind in _KIND_BY_EXT.items():
            path = folder / f"{recorded.content_hash}{ext}"
            if path.is_file():
                return self.put(
                    recorded.url,
                    path.read_text(encoding="utf-8"),
                    kind,
                    robots_allowed=recorded.robots_allowed,
                    run_id=run_id,
                )
        raise LookupError(f"no stored body for {recorded.url} ({recorded.content_hash})")

    def put_human(self, reviewer_id: str, body: str) -> Snapshot:
        """Record a reviewer's statement (spec 07): source `reviewer:<id>` on domain
        `reviewer.local`, type `human`, tier 1. Not fetched, so no robots and no run."""
        url = f"{HUMAN_URL_PREFIX}{reviewer_id}"
        source = self.sources.get_by_url(url) or self.sources.add(
            url, HUMAN_DOMAIN, SourceType.HUMAN, 1
        )
        row = self._store_body(
            source, body, "text", http_status=None, robots_allowed=None, run_id=None
        )
        return _snapshot(row)

    def put_file(self, url: str, path: Path, kind: BodyKind) -> Snapshot:
        """Register a vendored file published at `url`. Idempotent: an unchanged file
        returns its existing snapshot."""
        body = path.read_text(encoding="utf-8")
        latest = self.snapshots.latest(url)
        if latest and latest.content_hash == hashlib.sha256(body.encode()).hexdigest():
            return _snapshot(latest, cached=True)
        return self.put(url, body, kind, http_status=None, robots_allowed=None)

    def _store_body(
        self,
        source: SourceRow,
        body: str,
        kind: BodyKind,
        *,
        http_status: int | None,
        robots_allowed: bool | None,
        run_id: uuid.UUID | None,
    ) -> SnapshotRow:
        """Hash the body, write it content-addressed, add the `evidence.snapshots` row."""
        data = body.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        rel = SNAPSHOT_DIR / digest[:2] / f"{digest}{_EXT[kind]}"
        self._write(self.base_dir / rel, data)
        return self.snapshots.add(
            source.id,
            http_status=http_status,
            content_hash=digest,
            storage_uri=rel.as_posix(),
            robots_allowed=robots_allowed,
            fetched_by_run_id=run_id,
        )

    def _new_source(self, url: str) -> SourceRow:
        domain = registrable_domain(url)
        if domain is None:
            raise ValueError(f"no registrable domain: {url!r}")
        rule = self.config.domains.get(domain)
        source_type = rule.source_type if rule else self.config.default_source_type
        tier = rule.tier if rule else self.config.default_tier
        if self.sources.is_promoted_official(domain):
            source_type, tier = SourceType.OFFICIAL_SITE, 1
        return self.sources.add(url, domain, source_type, tier)

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        if path.exists():
            return  # content-addressed: same hash, same bytes
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    # ------------------------------------------------------------------ read
    def get(self, snapshot_id: int) -> Snapshot:
        return _snapshot(self.snapshots.get(snapshot_id))

    def fresh(self, url: str, max_age: timedelta) -> Snapshot | None:
        """The newest snapshot of `url` within `max_age`, marked `cached`."""
        row = self.snapshots.latest(url, max_age)
        if row is None:
            return None
        return _snapshot(row, cached=True, signals=injection_signals(self._raw(row)))

    def raw(self, snapshot_id: int) -> str:
        """The stored body. Private: never logged, shipped or published."""
        return self._raw(self.snapshots.get(snapshot_id))

    def text(self, snapshot_id: int) -> str:
        """The text quotes are checked against (satisfies `store.evidence_repo.SnapshotText`)."""
        row = self.snapshots.get(snapshot_id)
        body = self._raw(row)
        return html_to_text(body) if _kind(row) == "html" else body

    def _raw(self, row: SnapshotRow) -> str:
        if row.storage_uri is None:
            raise LookupError(f"snapshot {row.id} has no stored body")
        return (self.base_dir / row.storage_uri).read_text(encoding="utf-8")


def _kind(row: SnapshotRow) -> BodyKind:
    return _KIND_BY_EXT[Path(row.storage_uri or "").suffix]


def _snapshot(row: SnapshotRow, *, cached: bool = False, signals: Sequence[str] = ()) -> Snapshot:
    return Snapshot(
        id=row.id,
        url=row.source.url,
        domain=row.source.domain,
        source_type=row.source.source_type,
        trust_tier=row.source.trust_tier,
        retrieved_at=row.retrieved_at,
        content_hash=row.content_hash or "",
        robots_allowed=row.robots_allowed,
        cached=cached,
        injection_signals=tuple(signals),
    )
