"""SQLAlchemy 2.0 table mappings for the MVP schema.

db/schema.sql is the source of truth (enums, triggers, views, grants). These models
map onto it 1:1 for the repositories; they never create types (`create_type=False`).
tests/test_schema.py diffs them against a live database.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CHAR,
    BigInteger,
    Computed,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, ENUM, JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from nychotels.domain.models import (
    AccessMode,
    AgentRole,
    Airport,
    BedConfig,
    ClaimStatus,
    Decision,
    EntityStatus,
    EntityType,
    FeeKind,
    HotelStatus,
    MessageRole,
    PetsPolicy,
    PlaceKind,
    ReviewReason,
    ReviewStatus,
    RunStatus,
    RunTrigger,
    SourceType,
    Stance,
    SummaryStatus,
    TaskStatus,
    Theme,
    Verdict,
)


class Base(DeclarativeBase):
    type_annotation_map = {
        dict[str, Any]: JSONB,
        list[Any]: JSONB,
        datetime: DateTime(timezone=True),
    }


def pg_enum(py_enum: type[enum.Enum], name: str, schema: str) -> ENUM:
    return ENUM(
        py_enum,
        name=name,
        schema=schema,
        create_type=False,
        values_callable=lambda e: [m.value for m in e],
    )


def uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )


def ts_now() -> Mapped[datetime]:
    return mapped_column(server_default=func.now())


TraceId = String(32)  # char(32) in DDL
SpanId = String(16)

E_AGENT_ROLE = pg_enum(AgentRole, "agent_role", "pipeline")
E_ENTITY_TYPE = pg_enum(EntityType, "entity_type", "evidence")
E_CLAIM_STATUS = pg_enum(ClaimStatus, "claim_status", "evidence")


# =========================================================================== #
# public
# =========================================================================== #
class SchemaMigration(Base):
    __tablename__ = "schema_migrations"
    __table_args__ = {"schema": "public"}
    version: Mapped[str] = mapped_column(Text, primary_key=True)
    applied_at: Mapped[datetime] = ts_now()


# =========================================================================== #
# core
# =========================================================================== #
class Neighborhood(Base):
    __tablename__ = "neighborhoods"
    __table_args__ = {"schema": "core"}
    id: Mapped[int] = mapped_column(Integer, Identity(always=True), primary_key=True)
    slug: Mapped[str] = mapped_column(Text, unique=True)
    name: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(server_default="false")
    created_at: Mapped[datetime] = ts_now()


class Brand(Base):
    """Brand catalogue (spec 13), seeded from config/brands.yaml by `hotels db init`."""

    __tablename__ = "brands"
    __table_args__ = {"schema": "core"}
    id: Mapped[int] = mapped_column(Integer, Identity(always=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, unique=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("core.brands.id"))
    loyalty_program: Mapped[str | None] = mapped_column(Text)
    official_domains: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    aliases: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")


class Hotel(Base):
    __tablename__ = "hotels"
    __table_args__ = {"schema": "core"}
    id: Mapped[uuid.UUID] = uuid_pk()
    slug: Mapped[str] = mapped_column(Text, unique=True)
    dedupe_key: Mapped[str] = mapped_column(Text, unique=True)
    status: Mapped[HotelStatus] = mapped_column(
        pg_enum(HotelStatus, "hotel_status", "core"), server_default=HotelStatus.DISCOVERED.value
    )
    name: Mapped[str] = mapped_column(Text)
    seed_address: Mapped[str | None] = mapped_column(Text)
    seed_batch: Mapped[str | None] = mapped_column(Text)  # migration 003; set on insert only
    # Projected from accepted claims: only pipeline/gate.py writes these.
    neighborhood_id: Mapped[int | None] = mapped_column(ForeignKey("core.neighborhoods.id"))
    address_line1: Mapped[str | None] = mapped_column(Text)
    postal_code: Mapped[str | None] = mapped_column(Text)
    lat: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    lng: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    official_url: Mapped[str | None] = mapped_column(Text)
    # optional facts (spec 13, migration 007); brand_id from the accepted `brand` claim
    brand_id: Mapped[int | None] = mapped_column(ForeignKey("core.brands.id"))
    room_count: Mapped[int | None] = mapped_column(Integer)
    check_in_time: Mapped[time | None] = mapped_column(Time)
    check_out_time: Mapped[time | None] = mapped_column(Time)
    pets_allowed: Mapped[PetsPolicy | None] = mapped_column(
        pg_enum(PetsPolicy, "pets_policy", "core")
    )
    last_renovation_year: Mapped[int | None] = mapped_column(SmallInteger)  # migration 009
    # fees (spec 17, migration 013): projected from the accepted `mandatory_fee` / `pet_fee`
    mandatory_fee_kind: Mapped[FeeKind | None] = mapped_column(pg_enum(FeeKind, "fee_kind", "core"))
    mandatory_fee_amount_usd: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    mandatory_fee_name: Mapped[str | None] = mapped_column(Text)
    pet_fee_kind: Mapped[FeeKind | None] = mapped_column(pg_enum(FeeKind, "fee_kind", "core"))
    pet_fee_amount_usd: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    pet_fee_name: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    published_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = ts_now()
    updated_at: Mapped[datetime] = ts_now()


class NearbyPlace(Base):
    __tablename__ = "nearby_places"
    __table_args__ = (UniqueConstraint("hotel_id", "kind", "name"), {"schema": "core"})
    id: Mapped[uuid.UUID] = uuid_pk()
    hotel_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("core.hotels.id", ondelete="CASCADE"))
    status: Mapped[EntityStatus] = mapped_column(
        pg_enum(EntityStatus, "entity_status", "core"),
        server_default=EntityStatus.CANDIDATE.value,
    )
    kind: Mapped[PlaceKind] = mapped_column(pg_enum(PlaceKind, "place_kind", "core"))
    name: Mapped[str] = mapped_column(Text)
    lines: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    walk_minutes: Mapped[int | None] = mapped_column(SmallInteger)
    # restaurants (spec 15, migration 011): DOHMH cuisine, latest letter grade and its date
    category_detail: Mapped[str | None] = mapped_column(Text)
    inspection_grade: Mapped[str | None] = mapped_column(CHAR(1))
    inspection_date: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = ts_now()
    updated_at: Mapped[datetime] = ts_now()


class RoomType(Base):
    """A room type of a hotel (spec 14, migration 009): identity set by the room runner, the
    attribute columns projected by the gate from accepted claims."""

    __tablename__ = "room_types"
    __table_args__ = (UniqueConstraint("hotel_id", "name"), {"schema": "core"})
    id: Mapped[uuid.UUID] = uuid_pk()
    hotel_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("core.hotels.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(Text)
    status: Mapped[EntityStatus] = mapped_column(
        pg_enum(EntityStatus, "entity_status", "core"),
        server_default=EntityStatus.CANDIDATE.value,
    )
    sq_ft_min: Mapped[int | None] = mapped_column(Integer)
    sq_ft_max: Mapped[int | None] = mapped_column(Integer)
    bed_config: Mapped[BedConfig | None] = mapped_column(pg_enum(BedConfig, "bed_config", "core"))
    max_occupancy: Mapped[int | None] = mapped_column(SmallInteger)
    created_at: Mapped[datetime] = ts_now()
    updated_at: Mapped[datetime] = ts_now()


class HotelAirportAccess(Base):
    """Estimated airport times (spec 16, migration 012), written only by pipeline/airports.py."""

    __tablename__ = "hotel_airport_access"
    __table_args__ = {"schema": "core"}
    hotel_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("core.hotels.id", ondelete="CASCADE"), primary_key=True
    )
    airport: Mapped[Airport] = mapped_column(pg_enum(Airport, "airport", "core"), primary_key=True)
    mode: Mapped[AccessMode] = mapped_column(
        pg_enum(AccessMode, "access_mode", "core"), primary_key=True
    )
    minutes: Mapped[int | None] = mapped_column(Integer)
    transfers: Mapped[int | None] = mapped_column(Integer)
    route_summary: Mapped[str | None] = mapped_column(Text)
    geo_lat: Mapped[Decimal] = mapped_column(Numeric)
    geo_lng: Mapped[Decimal] = mapped_column(Numeric)
    computed_at: Mapped[datetime]
    method_version: Mapped[str] = mapped_column(Text)
    feed_versions: Mapped[dict[str, Any]]
    reference_departure: Mapped[datetime]


# =========================================================================== #
# evidence
# =========================================================================== #
class FieldPolicy(Base):
    __tablename__ = "field_policies"
    __table_args__ = {"schema": "evidence"}
    entity_type: Mapped[EntityType] = mapped_column(E_ENTITY_TYPE, primary_key=True)
    attribute: Mapped[str] = mapped_column(Text, primary_key=True)
    owner_role: Mapped[AgentRole] = mapped_column(E_AGENT_ROLE)
    required: Mapped[bool]
    min_sources: Mapped[int] = mapped_column(SmallInteger)
    confidence_threshold: Mapped[Decimal] = mapped_column(Numeric(3, 2))
    ttl_days: Mapped[int]
    description: Mapped[str | None] = mapped_column(Text)
    # the issuing agency's own record needs one source (spec 15, architecture section 6)
    authority_of_record: Mapped[bool] = mapped_column(server_default="false")


class Source(Base):
    __tablename__ = "sources"
    __table_args__ = {"schema": "evidence"}
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    url: Mapped[str] = mapped_column(Text, unique=True)
    domain: Mapped[str] = mapped_column(Text)
    source_type: Mapped[SourceType] = mapped_column(pg_enum(SourceType, "source_type", "evidence"))
    trust_tier: Mapped[int] = mapped_column(SmallInteger)
    first_seen_at: Mapped[datetime] = ts_now()


class Snapshot(Base):
    __tablename__ = "snapshots"
    __table_args__ = {"schema": "evidence"}
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("evidence.sources.id"))
    retrieved_at: Mapped[datetime] = ts_now()
    http_status: Mapped[int | None] = mapped_column(SmallInteger)
    content_hash: Mapped[str | None] = mapped_column(String(64))
    storage_uri: Mapped[str | None] = mapped_column(Text)
    robots_allowed: Mapped[bool | None]
    fetched_by_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline.agent_runs.id")
    )


class Claim(Base):
    __tablename__ = "claims"
    __table_args__ = (
        ForeignKeyConstraint(
            ["entity_type", "attribute"],
            ["evidence.field_policies.entity_type", "evidence.field_policies.attribute"],
        ),
        {"schema": "evidence"},
    )
    id: Mapped[uuid.UUID] = uuid_pk()
    hotel_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("core.hotels.id", ondelete="CASCADE"))
    entity_type: Mapped[EntityType] = mapped_column(E_ENTITY_TYPE)
    entity_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    attribute: Mapped[str] = mapped_column(Text)
    value: Mapped[Any] = mapped_column(JSONB)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("evidence.snapshots.id"))
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("pipeline.agent_runs.id"))
    asserted_by: Mapped[str | None] = mapped_column(Text)
    evidence_excerpt: Mapped[str] = mapped_column(Text)
    status: Mapped[ClaimStatus] = mapped_column(
        E_CLAIM_STATUS, server_default=ClaimStatus.PENDING.value
    )
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    observed_at: Mapped[datetime] = ts_now()
    expires_at: Mapped[datetime | None]
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("evidence.claims.id"))
    created_at: Mapped[datetime] = ts_now()
    updated_at: Mapped[datetime] = ts_now()


class Verification(Base):
    __tablename__ = "verifications"
    __table_args__ = {"schema": "evidence"}
    id: Mapped[uuid.UUID] = uuid_pk()
    claim_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("evidence.claims.id", ondelete="CASCADE")
    )
    agent_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pipeline.agent_runs.id"))
    evidence_snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("evidence.snapshots.id"))
    verdict: Mapped[Verdict] = mapped_column(pg_enum(Verdict, "verdict", "evidence"))
    observed_value: Mapped[Any | None] = mapped_column(JSONB)
    evidence_excerpt: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    rationale: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = ts_now()


# =========================================================================== #
# pipeline
# =========================================================================== #
class PipelineRun(Base):
    __tablename__ = "pipeline_runs"
    __table_args__ = {"schema": "pipeline"}
    id: Mapped[uuid.UUID] = uuid_pk()
    trigger: Mapped[RunTrigger] = mapped_column(pg_enum(RunTrigger, "run_trigger", "pipeline"))
    git_sha: Mapped[str | None] = mapped_column(Text)
    config: Mapped[dict[str, Any]] = mapped_column(server_default="{}")
    started_at: Mapped[datetime] = ts_now()
    finished_at: Mapped[datetime | None]
    trace_id: Mapped[str | None] = mapped_column(TraceId)


class Task(Base):
    __tablename__ = "tasks"
    __table_args__ = {"schema": "pipeline"}
    id: Mapped[uuid.UUID] = uuid_pk()
    pipeline_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline.pipeline_runs.id")
    )
    agent_role: Mapped[AgentRole] = mapped_column(E_AGENT_ROLE)
    hotel_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("core.hotels.id", ondelete="CASCADE"))
    payload: Mapped[dict[str, Any]] = mapped_column(server_default="{}")
    idempotency_key: Mapped[str] = mapped_column(Text)
    status: Mapped[TaskStatus] = mapped_column(
        pg_enum(TaskStatus, "task_status", "pipeline"), server_default=TaskStatus.QUEUED.value
    )
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    max_attempts: Mapped[int] = mapped_column(SmallInteger, server_default="3")
    run_after: Mapped[datetime] = ts_now()
    locked_by: Mapped[str | None] = mapped_column(Text)
    lease_expires_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = ts_now()
    updated_at: Mapped[datetime] = ts_now()
    finished_at: Mapped[datetime | None]


class AgentRun(Base):
    __tablename__ = "agent_runs"
    __table_args__ = {"schema": "pipeline"}
    id: Mapped[uuid.UUID] = uuid_pk()
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline.tasks.id", ondelete="SET NULL")
    )
    pipeline_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline.pipeline_runs.id")
    )
    agent_role: Mapped[AgentRole] = mapped_column(E_AGENT_ROLE)
    agent_version: Mapped[str] = mapped_column(Text)
    prompt_version: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    hotel_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("core.hotels.id", ondelete="SET NULL")
    )
    status: Mapped[RunStatus] = mapped_column(
        pg_enum(RunStatus, "run_status", "pipeline"), server_default=RunStatus.RUNNING.value
    )
    trace_id: Mapped[str] = mapped_column(TraceId)
    span_id: Mapped[str | None] = mapped_column(SpanId)
    input_tokens: Mapped[int] = mapped_column(server_default="0")
    output_tokens: Mapped[int] = mapped_column(server_default="0")
    cache_read_tokens: Mapped[int] = mapped_column(server_default="0")
    cache_write_tokens: Mapped[int] = mapped_column(server_default="0")
    tool_calls: Mapped[int] = mapped_column(server_default="0")
    web_search_requests: Mapped[int] = mapped_column(server_default="0")
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), server_default="0")
    started_at: Mapped[datetime] = ts_now()
    ended_at: Mapped[datetime | None]
    latency_ms: Mapped[int | None] = mapped_column(
        Computed("(EXTRACT(EPOCH FROM (ended_at - started_at)) * 1000)::integer")
    )
    error: Mapped[str | None] = mapped_column(Text)
    output_summary: Mapped[dict[str, Any] | None]


class ReviewItem(Base):
    __tablename__ = "review_queue"
    __table_args__ = {"schema": "pipeline"}
    id: Mapped[uuid.UUID] = uuid_pk()
    hotel_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("core.hotels.id", ondelete="CASCADE")
    )
    claim_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("evidence.claims.id", ondelete="CASCADE")
    )
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline.tasks.id", ondelete="SET NULL")
    )
    reason: Mapped[ReviewReason] = mapped_column(pg_enum(ReviewReason, "review_reason", "pipeline"))
    detail: Mapped[dict[str, Any]] = mapped_column(server_default="{}")
    status: Mapped[ReviewStatus] = mapped_column(
        pg_enum(ReviewStatus, "review_status", "pipeline"), server_default=ReviewStatus.OPEN.value
    )
    corrected_value: Mapped[Any | None] = mapped_column(JSONB)
    resolved_by: Mapped[str | None] = mapped_column(Text)
    resolution_note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = ts_now()
    resolved_at: Mapped[datetime | None]


class ResearchHint(Base):
    """db/migrations/001_research_hints.sql (spec 07)."""

    __tablename__ = "research_hints"
    __table_args__ = {"schema": "pipeline"}
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    hotel_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("core.hotels.id", ondelete="CASCADE"))
    attribute: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str] = mapped_column(Text)
    urls: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default="{}")
    created_by: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = ts_now()
    active: Mapped[bool] = mapped_column(server_default="true")


class OnboardingDecision(Base):
    """Append-only (UPDATE/DELETE raise in the DB)."""

    __tablename__ = "onboarding_decisions"
    __table_args__ = {"schema": "pipeline"}
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    hotel_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("core.hotels.id", ondelete="CASCADE"))
    decision: Mapped[Decision] = mapped_column(pg_enum(Decision, "decision", "pipeline"))
    hotel_confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    policy_version: Mapped[str] = mapped_column(Text)
    decided_by: Mapped[str] = mapped_column(Text)
    pipeline_run_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("pipeline.pipeline_runs.id")
    )
    trace_id: Mapped[str | None] = mapped_column(TraceId)
    claim_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), server_default="{}"
    )
    reasons: Mapped[list[Any]] = mapped_column(server_default="[]")
    created_at: Mapped[datetime] = ts_now()


# =========================================================================== #
# content
# =========================================================================== #
class HotelSummary(Base):
    __tablename__ = "hotel_summaries"
    __table_args__ = (UniqueConstraint("hotel_id", "version"), {"schema": "content"})
    id: Mapped[uuid.UUID] = uuid_pk()
    hotel_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("core.hotels.id", ondelete="CASCADE"))
    version: Mapped[int]
    status: Mapped[SummaryStatus] = mapped_column(
        pg_enum(SummaryStatus, "summary_status", "content"),
        server_default=SummaryStatus.DRAFT.value,
    )
    template_version: Mapped[str] = mapped_column(Text)
    headline: Mapped[str | None] = mapped_column(Text)
    body_md: Mapped[str] = mapped_column(Text)
    grounding_score: Mapped[Decimal | None] = mapped_column(Numeric(4, 3))
    agent_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pipeline.agent_runs.id"))
    created_at: Mapped[datetime] = ts_now()
    published_at: Mapped[datetime | None]


class SummaryStatement(Base):
    __tablename__ = "summary_statements"
    __table_args__ = (UniqueConstraint("summary_id", "position"), {"schema": "content"})
    id: Mapped[uuid.UUID] = uuid_pk()
    summary_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("content.hotel_summaries.id", ondelete="CASCADE")
    )
    position: Mapped[int] = mapped_column(SmallInteger)
    section: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)


class StatementCitation(Base):
    __tablename__ = "statement_citations"
    __table_args__ = {"schema": "content"}
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    statement_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("content.summary_statements.id", ondelete="CASCADE")
    )
    claim_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("evidence.claims.id"))
    snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("evidence.snapshots.id"))
    excerpt: Mapped[str | None] = mapped_column(Text)


class ReviewAspect(Base):
    """Counts per hotel x theme (spec 18, migration 015), written only by pipeline/aspects.py."""

    __tablename__ = "review_aspects"
    __table_args__ = {"schema": "content"}
    hotel_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("core.hotels.id", ondelete="CASCADE"), primary_key=True
    )
    theme: Mapped[Theme] = mapped_column(
        pg_enum(Theme, "review_theme", "content"), primary_key=True
    )
    positive: Mapped[int] = mapped_column(Integer)
    negative: Mapped[int] = mapped_column(Integer)
    neutral: Mapped[int] = mapped_column(Integer)
    sources: Mapped[int] = mapped_column(Integer)
    contested: Mapped[bool]
    computed_at: Mapped[datetime] = ts_now()


# =========================================================================== #
# private (no app_web grant of any kind)
# =========================================================================== #
class Observation(Base):
    """An editorial observation (spec 18): paraphrase and quote are private."""

    __tablename__ = "observations"
    __table_args__ = {"schema": "private"}
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    hotel_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("core.hotels.id", ondelete="CASCADE"))
    theme: Mapped[Theme] = mapped_column(pg_enum(Theme, "review_theme", "content"))
    stance: Mapped[Stance] = mapped_column(pg_enum(Stance, "observation_stance", "private"))
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("evidence.snapshots.id"))
    paraphrase: Mapped[str] = mapped_column(Text)
    evidence_quote: Mapped[str] = mapped_column(Text)
    agent_run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("pipeline.agent_runs.id"))
    observed_at: Mapped[datetime] = ts_now()


# =========================================================================== #
# chat (spec 19, migration 016; written by the chat API as app_chat)
# =========================================================================== #
class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = {"schema": "chat"}
    id: Mapped[uuid.UUID] = uuid_pk()
    created_at: Mapped[datetime] = ts_now()
    updated_at: Mapped[datetime] = ts_now()
    client_hash: Mapped[str | None] = mapped_column(Text)  # HMAC of the client IP, never the IP
    token_hash: Mapped[str] = mapped_column(CHAR(64))  # SHA-256 hex of the conversation token


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("conversation_id", "seq"), {"schema": "chat"})
    id: Mapped[uuid.UUID] = uuid_pk()
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat.conversations.id", ondelete="CASCADE")
    )
    seq: Mapped[int] = mapped_column(Integer)
    role: Mapped[MessageRole] = mapped_column(pg_enum(MessageRole, "message_role", "chat"))
    content: Mapped[str] = mapped_column(Text)
    reply: Mapped[dict[str, Any] | None]
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    trace_id: Mapped[str | None] = mapped_column(TraceId)
    created_at: Mapped[datetime] = ts_now()


class MessageCitation(Base):
    __tablename__ = "message_citations"
    __table_args__ = {"schema": "chat"}
    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat.messages.id", ondelete="CASCADE"), primary_key=True
    )
    hotel_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("core.hotels.id"), primary_key=True)
    fact_key: Mapped[str] = mapped_column(Text, primary_key=True)


class ShortlistItem(Base):
    __tablename__ = "shortlist_items"
    __table_args__ = {"schema": "chat"}
    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat.messages.id", ondelete="CASCADE"), primary_key=True
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat.conversations.id", ondelete="CASCADE")
    )
    hotel_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("core.hotels.id"), primary_key=True)
    position: Mapped[int] = mapped_column(SmallInteger)
    is_final_pick: Mapped[bool] = mapped_column(server_default="false")


# =========================================================================== #
# chat guardrails (spec 20, migration 017; written by the chat API as app_chat)
# =========================================================================== #
class GuardrailEvent(Base):
    __tablename__ = "guardrail_events"
    __table_args__ = {"schema": "chat"}
    id: Mapped[int] = mapped_column(BigInteger, autoincrement=True, primary_key=True)
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat.conversations.id", ondelete="CASCADE")
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("chat.messages.id", ondelete="CASCADE")
    )
    layer: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    trace_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = ts_now()


class RateLimitWindow(Base):
    __tablename__ = "rate_limit_windows"
    __table_args__ = {"schema": "chat"}
    ip_hash: Mapped[str] = mapped_column(Text, primary_key=True)
    window_start: Mapped[datetime] = mapped_column(primary_key=True)
    count: Mapped[int] = mapped_column(Integer)
