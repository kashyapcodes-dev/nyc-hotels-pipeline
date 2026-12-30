"""Row models the gate reads and plans over: field policies, live claims with their checks,
the other published hotels, review entries. Plain pydantic, no writes, so the pure
`pipeline/gate_decide.py` can use them without importing `store/publication.py`, which only
`pipeline/gate.py` may (tests/test_imports.py).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import JsonValue

from nychotels.domain.base import FrozenModel
from nychotels.domain.models import (
    AgentRole,
    ClaimStatus,
    EntityType,
    PlaceKind,
    ReviewReason,
    Verdict,
)


class PolicyRow(FrozenModel):
    entity_type: EntityType
    attribute: str
    required: bool
    min_sources: int
    confidence_threshold: float
    ttl_days: int
    authority_of_record: bool = False  # spec 15: the issuing agency's own record, one source


class StoredCheck(FrozenModel):
    verdict: Verdict
    domain: str | None
    trust_tier: int | None
    excerpt: str | None
    observed_at: datetime | None = None  # when the check was written (renews the TTL clock)


class StoredClaim(FrozenModel):
    """A live claim with its source and verifications."""

    id: uuid.UUID
    entity_type: EntityType
    entity_id: uuid.UUID
    attribute: str
    value: JsonValue
    status: ClaimStatus
    domain: str
    url: str
    trust_tier: int
    excerpt: str
    author_role: AgentRole | None
    observed_at: datetime
    checks: list[StoredCheck] = []
    place_kind: PlaceKind | None = None  # for a nearby_place claim: what kind of place


class PublishedHotel(FrozenModel):
    id: uuid.UUID
    dedupe_key: str
    name: str
    address_line1: str | None
    lat: float | None
    lng: float | None


class ReviewEntry(FrozenModel):
    """A failing required field."""

    attribute: str
    reason: ReviewReason
    claim_id: uuid.UUID | None
    detail: dict[str, JsonValue]


class ProjectedValues(FrozenModel):
    """What the gate hands `PublicationRepo.project`: accepted values by target column.
    `hotel` carries `brand_id` already resolved to the brand row's id; `places` and `rooms` are
    keyed by entity id; `unverified_places` stay `candidate` despite an accepted value;
    `verified_rooms` are the room types whose name and size were accepted."""

    hotel: dict[str, JsonValue] = {}
    places: dict[uuid.UUID, dict[str, JsonValue]] = {}
    unverified_places: frozenset[uuid.UUID] = frozenset()
    rooms: dict[uuid.UUID, dict[str, JsonValue]] = {}
    verified_rooms: frozenset[uuid.UUID] = frozenset()
