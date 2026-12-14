"""One-off: read the notes reviewers already wrote and record the facts they state.

Walks `audit.review_events` (every approve, correct and hint carries its note), runs the same
note reader and the same human-claim + gate path as a live resolution (`review.apply_note`),
once per note, attributed to the reviewer who wrote it. Idempotent: a note whose facts are
already recorded dedupes to the same claims. Live (calls the model); counts only in its output.
"""

from __future__ import annotations

import dataclasses
import uuid

from pydantic import BaseModel, ConfigDict
from sqlalchemy import text

from nychotels.pipeline import review
from nychotels.pipeline.review import Resolution, ReviewDeps
from nychotels.store.review_repo import ReviewRepo

_NOTES = text(
    """SELECT DISTINCT ON (e.review_queue_id, e.note) e.review_queue_id, e.note, e.actor
         FROM audit.review_events e
        WHERE e.note IS NOT NULL AND e.review_queue_id IS NOT NULL
        ORDER BY e.review_queue_id, e.note, e.id"""
)


class BackfillReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    notes_read: int
    notes_with_facts: int
    hotels_regated: int


async def backfill_notes(deps: ReviewDeps) -> BackfillReport:
    """Needs `deps.llm`. Each note is one model call and one transaction."""
    if deps.llm is None:
        raise review.ReviewError("no model client: set ANTHROPIC_API_KEY")
    with deps.engine.connect() as conn:
        notes = [(r.review_queue_id, str(r.note), str(r.actor)) for r in conn.execute(_NOTES)]
    blank = Resolution(message="")
    with_facts = 0
    hotels: set[uuid.UUID] = set()
    for item_id, note, actor in notes:
        out = await review.apply_note(
            dataclasses.replace(deps, reviewer_id=actor), item_id, note, blank
        )
        if out is not blank:
            with_facts += 1
            with deps.engine.connect() as conn:
                hotels.add(ReviewRepo(conn).get(item_id).hotel_id)
    return BackfillReport(
        notes_read=len(notes), notes_with_facts=with_facts, hotels_regated=len(hotels)
    )
