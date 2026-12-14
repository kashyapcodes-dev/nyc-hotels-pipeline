"""Review read model (spec 07): the open queue, one item with its claims and hints, and the
one-line summary of why a person is needed. Reads only; nothing here writes."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from pydantic import JsonValue
from sqlalchemy import Connection

from nychotels.domain.fields import FIELDS, FieldSpec
from nychotels.domain.models import EntityType, ReviewReason, Verdict
from nychotels.pipeline import gate
from nychotels.pipeline.review.models import ItemView, ReviewError
from nychotels.store.review_repo import HintRepo, ReviewClaim, ReviewItemRow, ReviewRepo

OFFICIAL_URL = gate.OFFICIAL_URL


def field_of(attribute: str) -> FieldSpec:
    """Attributes are unique across entity types in the MVP catalogue."""
    for spec in FIELDS.values():
        if spec.attribute == attribute:
            return spec
    raise ReviewError(f"unknown field {attribute!r}")


def open_items(conn: Connection) -> list[ReviewItemRow]:
    return ReviewRepo(conn).open_items()


def split_official(
    items: Sequence[ReviewItemRow],
) -> tuple[list[ReviewItemRow], list[ReviewItemRow]]:
    """(official website items, the rest): the UI lists the first group above the second."""
    official = [i for i in items if i.attribute == OFFICIAL_URL]
    return official, [i for i in items if i.attribute != OFFICIAL_URL]


def view(conn: Connection, item_id: uuid.UUID) -> ItemView:
    repo = ReviewRepo(conn)
    item = repo.get(item_id)
    hints = HintRepo(conn).for_hotel(item.hotel_id, active_only=False)
    attribute = item.attribute
    if attribute is None:  # a task item (max_retries)
        return ItemView(
            item=item,
            entity_type=None,
            claims=[],
            hints=hints,
            correctable=False,
            summary=summarize(item, []),
        )
    spec = field_of(attribute)
    claims = repo.claims(item.hotel_id, spec.entity_type, attribute)
    if spec.entity_type is EntityType.NEARBY_PLACE:
        # the place the gate judged is the one its best claim is about
        place = next((c.entity_id for c in claims if c.id == item.claim_id), None)
        claims = [c for c in claims if c.entity_id == place]
    return ItemView(
        item=item,
        entity_type=spec.entity_type,
        claims=claims,
        hints=hints,
        correctable=spec.correctable,
        summary=summarize(item, claims),
    )


def summarize(item: ReviewItemRow, claims: Sequence[ReviewClaim]) -> str:
    """Why the item is queued and what to check, from the gate's numbers and the values seen.
    Quotes no value or page text."""
    if item.attribute is None:
        return "A task kept failing. Check the last error, then retry it or reject the hotel."
    if item.reason is ReviewReason.MISSING:
        return "No website claim yet. Correct it with the hotel's own URL, or research again."
    if not claims:
        return "No live claim. Find the value: research again, or correct it if offered."

    spec = field_of(item.attribute)
    seen = [c.value for c in claims] + [
        k.observed_value
        for c in claims
        for k in c.checks
        if k.verdict is Verdict.CONTRADICTS and k.observed_value is not None
    ]
    distinct: list[JsonValue] = []
    for value in seen:
        if not any(spec.matches(value, other) for other in distinct):
            distinct.append(value)

    d = item.detail
    have, need = d.get("independent_sources"), d.get("min_sources")
    confidence, threshold = d.get("confidence"), d.get("threshold")
    if len(distinct) > 1:
        return f"Sources disagree: {len(distinct)} different values. Check which one is right."
    if item.reason is ReviewReason.CONFLICT:
        return "A verifier contradicts this value. Read its rationale and check which is right."
    if isinstance(have, int) and isinstance(need, int) and have < need:
        return (
            f"Not enough support: {have} of {need} required independent sources. "
            "Check the value yourself."
        )
    if isinstance(confidence, float) and isinstance(threshold, float) and confidence < threshold:
        return (
            f"Sources agree, but confidence {confidence:.2f} is below the required "
            f"{threshold:.2f}. Check that the value is correct."
        )
    return "Check the claims below against their sources."
