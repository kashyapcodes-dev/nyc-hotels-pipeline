"""Cross-module value types: enums mirroring the Postgres enums, and pydantic models
passed between the pipeline, agents and store. No I/O here.

Enum values must match `CREATE TYPE` in db/schema.sql; tests/test_schema.py checks them.
"""

from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Annotated, Self

from pydantic import Field, JsonValue, StringConstraints, model_validator

from nychotels.domain.base import StrictFrozenModel

# --------------------------------------------------------------------------- #
# Enums (mirror db/schema.sql)
# --------------------------------------------------------------------------- #


class AgentRole(StrEnum):
    EXPLORER = "explorer"
    VERIFIER = "verifier"
    SUMMARIZER = "summarizer"
    SYSTEM = "system"
    DETAILS = "details"  # optional hotel facts (spec 13, migration 006)
    ROOM = "room"  # room types and renovation year (spec 14, migration 008)
    PLACES = "places"  # deterministic local places, no LLM (spec 15, migration 010)
    REVIEW = "review"  # editorial pages -> private observations (spec 18, migration 014)
    RETRO = "retro"  # learning loop: signals -> findings, no tools (spec 22, migration 018)


# Roles that are deterministic code: their claims are checked only by code of the same class
# (`verifications_independent` trigger, architecture section 4 fix 1) and never by a verifier.
SYSTEM_CLASS = frozenset({AgentRole.SYSTEM, AgentRole.PLACES})


class Theme(StrEnum):
    # What an editorial observation is about (spec 09 themes); mirrors `content.review_theme`.
    # No docstring: pydantic puts it in the extractor's output schema, which is part of the
    # cassette key (spec 18 moved this enum here without changing any recorded request).
    LOCATION = "location"
    TRANSIT = "transit"
    ROOMS = "rooms"
    NOISE = "noise"
    SERVICE = "service"
    CLEANLINESS = "cleanliness"
    AMENITIES = "amenities"
    DINING = "dining"
    VIEWS = "views"
    VALUE = "value"
    ACCESSIBILITY = "accessibility"


class Stance(StrEnum):
    # How a page presents a theme for a guest; mirrors `private.observation_stance`. No
    # docstring, for the same reason as `Theme`.
    POSITIVE = "positive"
    NEGATIVE = "negative"
    NEUTRAL = "neutral"


class PetsPolicy(StrEnum):
    """`core.pets_policy` (spec 13). `yes` = pets accepted, with or without a fee."""

    YES = "yes"
    NO = "no"
    SERVICE_ANIMALS_ONLY = "service_animals_only"


class FeeKind(StrEnum):
    """`core.fee_kind` (spec 17): how a mandatory or pet fee is charged."""

    NONE = "none"
    PER_NIGHT = "per_night"
    PER_STAY = "per_stay"


class BedConfig(StrEnum):
    """`core.bed_config` (spec 14): the bed setup of a room type, exact synonyms only."""

    KING = "king"
    QUEEN = "queen"
    TWO_QUEENS = "two_queens"
    DOUBLE = "double"
    TWO_DOUBLES = "two_doubles"
    TWIN = "twin"
    TWO_TWINS = "two_twins"
    BUNK = "bunk"
    OTHER = "other"


class MessageRole(StrEnum):
    """`chat.message_role` (spec 19, migration 016)."""

    USER = "user"
    ASSISTANT = "assistant"


class HotelStatus(StrEnum):
    DISCOVERED = "discovered"
    ENRICHING = "enriching"
    VERIFYING = "verifying"
    NEEDS_REVIEW = "needs_review"
    PUBLISHED = "published"
    REJECTED = "rejected"


class EntityStatus(StrEnum):
    CANDIDATE = "candidate"
    VERIFIED = "verified"
    REJECTED = "rejected"


class PlaceKind(StrEnum):
    SUBWAY_STATION = "subway_station"
    RESTAURANT = "restaurant"  # restaurant, cafe, bar, attraction, grocery: spec 15, migration 010
    CAFE = "cafe"
    BAR = "bar"
    ATTRACTION = "attraction"
    GROCERY = "grocery"


class Airport(StrEnum):
    """Spec 16, migration 012."""

    JFK = "jfk"
    LGA = "lga"
    EWR = "ewr"


class AccessMode(StrEnum):
    TRANSIT = "transit"
    CAR = "car"


class EntityType(StrEnum):
    HOTEL = "hotel"
    NEARBY_PLACE = "nearby_place"
    ROOM_TYPE = "room_type"  # spec 14, migration 008


class SourceType(StrEnum):
    OFFICIAL_SITE = "official_site"
    OTA = "ota"
    NEWS = "news"
    MAP_PROVIDER = "map_provider"
    TRANSIT_AUTHORITY = "transit_authority"
    GOVERNMENT = "government"
    HUMAN = "human"
    OTHER = "other"


class ClaimStatus(StrEnum):
    PENDING = "pending"
    VERIFIED = "verified"
    CONFLICTED = "conflicted"
    INSUFFICIENT = "insufficient"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class Verdict(StrEnum):
    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    INSUFFICIENT = "insufficient"


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    ESCALATED = "escalated"


class RunStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class RunTrigger(StrEnum):
    MANUAL = "manual"
    EVAL = "eval"


class ReviewReason(StrEnum):
    LOW_CONFIDENCE = "low_confidence"
    CONFLICT = "conflict"
    SINGLE_SOURCE = "single_source"
    MAX_RETRIES = "max_retries"
    MISSING = "missing"  # no claim for the official website (migration 004)


class ReviewStatus(StrEnum):
    OPEN = "open"
    APPROVED = "approved"
    REJECTED = "rejected"
    CORRECTED = "corrected"


class Decision(StrEnum):
    PUBLISHED = "published"
    QUEUED_FOR_REVIEW = "queued_for_review"
    REJECTED = "rejected"


class SummaryStatus(StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"
    SUPERSEDED = "superseded"


# --------------------------------------------------------------------------- #
# Values
# --------------------------------------------------------------------------- #

NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Geo(StrictFrozenModel):
    """A WGS84 point. Value of the `geo` claim; projects to hotels.lat / hotels.lng."""

    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class Guidance(StrictFrozenModel):
    """A reviewer's hint on where to look (architecture §6). Never a value, never trust.
    `attribute` None = the whole hotel."""

    attribute: NonEmptyStr | None = None
    note: NonEmptyStr
    urls: list[NonEmptyStr] = Field(default_factory=list[str], max_length=3)


class SeedHotel(StrictFrozenModel):
    """One entry of data/seed/*.yaml: identity hint only, not verified data.
    `seed_geo` (bulk import, spec 11) is used for dedupe at convert time only; loading
    ignores it and it never reaches a hotel column."""

    name: NonEmptyStr
    address: NonEmptyStr
    seed_geo: Geo | None = None


SEED_BATCH_PATTERN = r"^[a-z0-9-]+$"  # `hotels seed load --batch`, core.hotels.seed_batch


class AgentRunStart(StrictFrozenModel):
    """Opens a `pipeline.agent_runs` row (status `running`). Written via the harness RunLog."""

    agent_role: AgentRole
    agent_version: NonEmptyStr
    prompt_version: NonEmptyStr
    model: NonEmptyStr
    trace_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
    span_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")] | None = None
    pipeline_run_id: uuid.UUID | None = None
    task_id: uuid.UUID | None = None
    hotel_id: uuid.UUID | None = None


class AgentRunEnd(StrictFrozenModel):
    """Finalizes an agent_runs row. `output_summary` is small typed data, never page text."""

    status: RunStatus
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    tool_calls: int = Field(default=0, ge=0)
    web_search_requests: int = Field(default=0, ge=0)  # server-side searches (not tool_calls)
    cost_usd: float = Field(default=0.0, ge=0)
    error: str | None = None
    output_summary: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])


class NewClaim(StrictFrozenModel):
    """Input to ClaimRepo.add. Exactly one author: an agent run or a human reviewer."""

    hotel_id: uuid.UUID
    entity_type: EntityType
    entity_id: uuid.UUID
    attribute: NonEmptyStr
    value: JsonValue
    snapshot_id: int
    evidence_excerpt: NonEmptyStr
    agent_run_id: uuid.UUID | None = None
    asserted_by: NonEmptyStr | None = None

    @model_validator(mode="after")
    def _one_author(self) -> Self:
        if (self.agent_run_id is None) == (self.asserted_by is None):
            raise ValueError("a claim needs exactly one author: agent_run_id or asserted_by")
        return self
