"""`private.observations` and `content.review_aspects` (spec 18).

Observations are editorial findings kept privately: `paraphrase` and `evidence_quote` are never
granted to `app_web` and never leave this layer except to the summarizer and `hotels explain`
(this machine only). The repo re-checks provenance at write like `ClaimRepo`: a row whose quote
is not literally in its snapshot's text, or is shorter than 8 characters, is rejected. Existing
rows are never edited or deleted. Aspects (counts per theme) are replaced by `pipeline/aspects.py`.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field
from sqlalchemy import Connection, text

from nychotels.domain.aspects import MIN_QUOTE_CHARS, CoveredPage, ThemeAspect
from nychotels.domain.base import FrozenModel
from nychotels.domain.models import Stance, Theme
from nychotels.domain.text import normalize_whitespace, quote_in_text, registrable_domain
from nychotels.store.evidence_repo import SnapshotText


class ObservationRejectedError(ValueError):
    """The observation fails provenance and was not written. The message never carries text."""


class NewObservation(FrozenModel):
    hotel_id: uuid.UUID
    theme: Theme
    stance: Stance
    snapshot_id: int
    paraphrase: str = Field(repr=False)
    evidence_quote: str = Field(repr=False)
    agent_run_id: uuid.UUID


class StoredObservation(FrozenModel):
    """A stored observation with its source. Private text is kept out of reprs."""

    id: int
    theme: Theme
    stance: Stance
    snapshot_id: int
    domain: str
    tier: int
    url: str
    paraphrase: str = Field(repr=False)
    evidence_quote: str = Field(repr=False)
    observed_at: datetime
    retrieved_at: datetime


_COLUMNS = (
    "o.id, o.theme::text AS theme, o.stance::text AS stance, o.snapshot_id, s.domain,"
    " s.trust_tier AS tier, s.url, o.paraphrase, o.evidence_quote, o.observed_at,"
    " sn.retrieved_at"
)
_FROM = (
    "FROM private.observations o"
    " JOIN evidence.snapshots sn ON sn.id = o.snapshot_id"
    " JOIN evidence.sources s ON s.id = sn.source_id"
)


class ObservationReader:
    """Reads of `private.observations` (no snapshot text needed)."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def now(self) -> datetime:
        return self.conn.execute(text("SELECT now()")).scalar_one()

    def all_for(self, hotel_id: uuid.UUID) -> list[StoredObservation]:
        """Every stored observation of a hotel, oldest first (insertion order)."""
        rows = self.conn.execute(
            text(f"SELECT {_COLUMNS} {_FROM} WHERE o.hotel_id = :h ORDER BY o.id"), {"h": hotel_id}
        )
        return [StoredObservation.model_validate(r._mapping) for r in rows]

    def covered(self, hotel_id: uuid.UUID, window_days: int) -> list[CoveredPage]:
        """Pages (domain, URL) with an in-window observation: what a pass must not repeat."""
        rows = self.conn.execute(
            text(
                "SELECT DISTINCT s.domain, s.url "
                f"{_FROM} WHERE o.hotel_id = :h"
                " AND o.observed_at >= now() - make_interval(days => :d)"
                " ORDER BY s.domain, s.url"
            ),
            {"h": hotel_id, "d": window_days},
        )
        return [CoveredPage.model_validate(r._mapping) for r in rows]

    def own_domains(self, hotel_id: uuid.UUID) -> set[str]:
        """Registrable domain of the hotel's accepted official URL, plus the official domains
        of its accepted brand (spec 13): pages that are not independent of the hotel."""
        row = self.conn.execute(
            text(
                "SELECT h.official_url, b.official_domains FROM core.hotels h"
                " LEFT JOIN core.brands b ON b.id = h.brand_id WHERE h.id = :h"
            ),
            {"h": hotel_id},
        ).one()
        own = {d.lower() for d in (row.official_domains or [])}
        if row.official_url:
            domain = registrable_domain(row.official_url)
            if domain is not None:
                own.add(domain)
        return own

    def has_succeeded_run(self, hotel_id: uuid.UUID) -> bool:
        """A `review` run of this hotel finished successfully (the aspects pass has run)."""
        found = self.conn.execute(
            text(
                "SELECT 1 FROM pipeline.agent_runs WHERE hotel_id = :h"
                " AND agent_role = 'review' AND status = 'succeeded' LIMIT 1"
            ),
            {"h": hotel_id},
        ).scalar_one_or_none()
        return found is not None

    def published_with_data(self) -> list[uuid.UUID]:
        """Published hotels with observations or aspect rows (the free recompute), by slug."""
        return list(
            self.conn.execute(
                text(
                    "SELECT h.id FROM core.hotels h WHERE h.status = 'published'"
                    " AND (EXISTS (SELECT 1 FROM private.observations o WHERE o.hotel_id = h.id)"
                    " OR EXISTS (SELECT 1 FROM content.review_aspects a WHERE a.hotel_id = h.id))"
                    " ORDER BY h.slug"
                )
            ).scalars()
        )


class ObservationRepo(ObservationReader):
    """Reads plus `add`, which re-checks provenance against the snapshot text."""

    def __init__(self, conn: Connection, snapshot_text: SnapshotText) -> None:
        super().__init__(conn)
        self.snapshot_text = snapshot_text

    def add(self, new: NewObservation) -> bool:
        """Insert one observation; False when the same (hotel, snapshot, theme, quote) is
        already stored. Raises `ObservationRejectedError` when the quote is too short or not
        literally in the snapshot."""
        quote = normalize_whitespace(new.evidence_quote)
        if len(quote) < MIN_QUOTE_CHARS or not normalize_whitespace(new.paraphrase):
            raise ObservationRejectedError("quote or paraphrase too short")
        if not quote_in_text(quote, self.snapshot_text(new.snapshot_id)):
            raise ObservationRejectedError(f"quote not in snapshot {new.snapshot_id}")
        inserted = self.conn.execute(
            text(
                "INSERT INTO private.observations (hotel_id, theme, stance, snapshot_id,"
                " paraphrase, evidence_quote, agent_run_id)"
                " VALUES (:hotel, CAST(:theme AS content.review_theme),"
                " CAST(:stance AS private.observation_stance), :snap, :para, :quote, :run)"
                " ON CONFLICT (hotel_id, snapshot_id, theme, stance, md5(evidence_quote)) DO NOTHING"
            ),
            {
                "hotel": new.hotel_id,
                "theme": new.theme.value,
                "stance": new.stance.value,
                "snap": new.snapshot_id,
                "para": normalize_whitespace(new.paraphrase),
                "quote": quote,
                "run": new.agent_run_id,
            },
        ).rowcount
        return inserted == 1


class AspectRepo:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def for_hotel(self, hotel_id: uuid.UUID) -> list[ThemeAspect]:
        rows = self.conn.execute(
            text(
                "SELECT theme::text AS theme, positive, negative, neutral, sources, contested"
                " FROM content.review_aspects WHERE hotel_id = :h ORDER BY theme"
            ),
            {"h": hotel_id},
        )
        by_order = {t: i for i, t in enumerate(Theme)}
        found = [ThemeAspect.model_validate(r._mapping) for r in rows]
        return sorted(found, key=lambda a: by_order[a.theme])

    def replace(self, hotel_id: uuid.UUID, aspects: list[ThemeAspect]) -> tuple[int, int]:
        """Upsert the shown themes and delete the rest, in the caller's transaction. Returns
        (rows written, rows deleted)."""
        keep = [a.theme.value for a in aspects]
        deleted = self.conn.execute(
            text(
                "DELETE FROM content.review_aspects WHERE hotel_id = :h"
                " AND NOT (theme::text = ANY(CAST(:keep AS text[])))"
            ),
            {"h": hotel_id, "keep": keep},
        ).rowcount
        for a in aspects:
            self.conn.execute(
                text(
                    "INSERT INTO content.review_aspects (hotel_id, theme, positive, negative,"
                    " neutral, sources, contested, computed_at) VALUES (:h,"
                    " CAST(:theme AS content.review_theme), :p, :n, :u, :s, :c, now())"
                    " ON CONFLICT (hotel_id, theme) DO UPDATE SET positive = :p, negative = :n,"
                    " neutral = :u, sources = :s, contested = :c, computed_at = now()"
                ),
                {
                    "h": hotel_id,
                    "theme": a.theme.value,
                    "p": a.positive,
                    "n": a.negative,
                    "u": a.neutral,
                    "s": a.sources,
                    "c": a.contested,
                },
            )
        return len(aspects), deleted
