"""Review repositories: the explain read models, research hints and the review queue.

Each repository takes an open SQLAlchemy Connection; the caller owns the transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from pydantic import JsonValue
from sqlalchemy import (
    Connection,
    Text,
    cast,
    func,
    select,
    type_coerce,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB, insert

from nychotels.domain.base import FrozenModel
from nychotels.domain.gate_reason import StoredReason
from nychotels.domain.models import (
    AgentRole,
    ClaimStatus,
    Decision,
    EntityType,
    HotelStatus,
    ReviewReason,
    ReviewStatus,
    RunStatus,
    TaskStatus,
    Verdict,
)
from nychotels.store.claim_query import LIVE, check_query, claim_query
from nychotels.store.models import (
    AgentRun,
    Claim,
    Hotel,
    OnboardingDecision,
    ResearchHint,
    ReviewItem,
    Source,
    Task,
    Verification,
)


class ReviewRow(FrozenModel):
    hotel_slug: str
    reason: ReviewReason
    detail: dict[str, JsonValue]


class DecisionRow(FrozenModel):
    decision: Decision
    hotel_confidence: float
    policy_version: str
    decided_by: str
    trace_id: str | None
    pipeline_run_id: uuid.UUID | None
    claim_ids: list[uuid.UUID]
    reasons: list[StoredReason]
    created_at: datetime


class CheckDetail(FrozenModel):
    claim_id: uuid.UUID
    verdict: Verdict
    observed_value: JsonValue | None
    domain: str | None
    trust_tier: int | None
    excerpt: str | None
    rationale: str


class ClaimDetail(FrozenModel):
    id: uuid.UUID
    entity_type: EntityType
    attribute: str
    value: JsonValue
    status: ClaimStatus
    confidence: float | None
    domain: str
    trust_tier: int
    url: str
    author_role: AgentRole | None
    excerpt: str


class RunDetail(FrozenModel):
    agent_role: AgentRole
    agent_version: str
    model: str
    status: RunStatus
    cost_usd: float
    latency_ms: int | None
    trace_id: str
    error: str | None


class ExplainRepo:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def open_reviews(self, hotel_id: uuid.UUID | None = None) -> list[ReviewRow]:
        query = (
            select(Hotel.slug.label("hotel_slug"), ReviewItem.reason, ReviewItem.detail)
            .join(Hotel, Hotel.id == ReviewItem.hotel_id)
            .where(ReviewItem.status == ReviewStatus.OPEN)
            .order_by(Hotel.slug, ReviewItem.created_at, ReviewItem.detail["attribute"].astext)
        )
        if hotel_id is not None:
            query = query.where(ReviewItem.hotel_id == hotel_id)
        return [ReviewRow.model_validate(r._mapping) for r in self.conn.execute(query)]

    def latest_decision(self, hotel_id: uuid.UUID) -> DecisionRow | None:
        d = OnboardingDecision
        row = self.conn.execute(
            select(
                d.decision,
                d.hotel_confidence,
                d.policy_version,
                d.decided_by,
                d.trace_id,
                d.pipeline_run_id,
                d.claim_ids,
                d.reasons,
                d.created_at,
            )
            .where(d.hotel_id == hotel_id)
            .order_by(d.id.desc())
            .limit(1)
        ).one_or_none()
        return None if row is None else DecisionRow.model_validate(row._mapping)

    def claims(self, hotel_id: uuid.UUID) -> list[ClaimDetail]:
        """Every claim of a hotel, retired ones included."""
        query = (
            claim_query(
                Claim.id,
                Claim.entity_type,
                Claim.attribute,
                Claim.value,
                Claim.status,
                Claim.confidence,
                Source.domain,
                Source.trust_tier,
                Source.url,
                AgentRun.agent_role.label("author_role"),
                Claim.evidence_excerpt.label("excerpt"),
            )
            .where(Claim.hotel_id == hotel_id)
            .order_by(Claim.attribute, Claim.created_at, Source.url, cast(Claim.value, Text))
        )
        return [ClaimDetail.model_validate(r._mapping) for r in self.conn.execute(query)]

    def checks(self, hotel_id: uuid.UUID) -> list[CheckDetail]:
        query = (
            check_query(
                Verification.claim_id,
                Verification.verdict,
                Verification.observed_value,
                Source.domain,
                Source.trust_tier,
                Verification.evidence_excerpt.label("excerpt"),
                Verification.rationale,
            )
            .join(Claim, Claim.id == Verification.claim_id)
            .where(Claim.hotel_id == hotel_id)
            .order_by(Verification.created_at, Source.url)
        )
        return [CheckDetail.model_validate(r._mapping) for r in self.conn.execute(query)]

    def runs(self, hotel_id: uuid.UUID) -> list[RunDetail]:
        query = (
            select(
                AgentRun.agent_role,
                AgentRun.agent_version,
                AgentRun.model,
                AgentRun.status,
                AgentRun.cost_usd,
                AgentRun.latency_ms,
                AgentRun.trace_id,
                AgentRun.error,
            )
            .where(AgentRun.hotel_id == hotel_id)
            .order_by(AgentRun.started_at)
        )
        return [RunDetail.model_validate(r._mapping) for r in self.conn.execute(query)]


class HintRow(FrozenModel):
    id: int
    hotel_id: uuid.UUID
    attribute: str | None
    note: str
    urls: list[str]
    created_by: str
    created_at: datetime
    active: bool


class HintRepo:
    """pipeline.research_hints: a reviewer's note and links. Never a value, never trust."""

    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def add(
        self,
        hotel_id: uuid.UUID,
        attribute: str | None,
        note: str,
        urls: Sequence[str],
        created_by: str,
    ) -> int:
        return self.conn.execute(
            insert(ResearchHint)
            .values(
                hotel_id=hotel_id,
                attribute=attribute,
                note=note,
                urls=list(urls),
                created_by=created_by,
            )
            .returning(ResearchHint.id)
        ).scalar_one()

    def for_hotel(self, hotel_id: uuid.UUID, *, active_only: bool = True) -> list[HintRow]:
        """Oldest first, so payloads (and their prompts) are stable."""
        query = select(
            ResearchHint.id,
            ResearchHint.hotel_id,
            ResearchHint.attribute,
            ResearchHint.note,
            ResearchHint.urls,
            ResearchHint.created_by,
            ResearchHint.created_at,
            ResearchHint.active,
        ).where(ResearchHint.hotel_id == hotel_id)
        if active_only:
            query = query.where(ResearchHint.active)
        query = query.order_by(ResearchHint.created_at, ResearchHint.id)
        return [HintRow.model_validate(r._mapping) for r in self.conn.execute(query)]

    def deactivate(self, hint_id: int) -> bool:
        """True if an active hint was switched off."""
        return (
            self.conn.execute(
                update(ResearchHint)
                .where(ResearchHint.id == hint_id, ResearchHint.active)
                .values(active=False)
            ).rowcount
            == 1
        )


class ReviewItemRow(FrozenModel):
    id: uuid.UUID
    hotel_id: uuid.UUID
    hotel_slug: str
    hotel_name: str
    hotel_status: HotelStatus
    claim_id: uuid.UUID | None
    task_id: uuid.UUID | None
    reason: ReviewReason
    detail: dict[str, JsonValue]
    status: ReviewStatus
    resolved_by: str | None
    created_at: datetime
    researching: bool = False  # the hotel has a queued or running task

    @property
    def attribute(self) -> str | None:
        found = self.detail.get("attribute")
        return found if isinstance(found, str) else None


class ReviewCheck(FrozenModel):
    verdict: Verdict
    observed_value: JsonValue | None
    domain: str | None
    trust_tier: int | None
    url: str | None
    excerpt: str | None
    rationale: str
    trace_id: str | None


class ReviewClaim(FrozenModel):
    """A competing claim as the reviewer sees it (private excerpt included: local UI only)."""

    id: uuid.UUID
    entity_type: EntityType
    entity_id: uuid.UUID
    attribute: str
    value: JsonValue
    status: ClaimStatus
    confidence: float | None
    domain: str
    trust_tier: int
    url: str
    snapshot_id: int
    excerpt: str
    author_role: AgentRole | None
    asserted_by: str | None
    trace_id: str | None
    checks: list[ReviewCheck] = []


_REVIEW_COLS = (
    ReviewItem.id,
    ReviewItem.hotel_id,
    Hotel.slug.label("hotel_slug"),
    Hotel.name.label("hotel_name"),
    Hotel.status.label("hotel_status"),
    ReviewItem.claim_id,
    ReviewItem.task_id,
    ReviewItem.reason,
    ReviewItem.detail,
    ReviewItem.status,
    ReviewItem.resolved_by,
    ReviewItem.created_at,
)


class ReviewRepo:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    def _live_task(self) -> Any:
        return (
            select(Task.id)
            .where(
                Task.hotel_id == ReviewItem.hotel_id,
                Task.status.in_([TaskStatus.QUEUED, TaskStatus.RUNNING]),
            )
            .exists()
            .label("researching")
        )

    def open_items(self) -> list[ReviewItemRow]:
        """Open items, oldest first (`official_url` ones included: callers split them)."""
        query = (
            select(*_REVIEW_COLS, self._live_task())
            .join(Hotel, Hotel.id == ReviewItem.hotel_id)
            .where(ReviewItem.status == ReviewStatus.OPEN)
            .order_by(ReviewItem.created_at, Hotel.slug, ReviewItem.detail["attribute"].astext)
        )
        return [ReviewItemRow.model_validate(r._mapping) for r in self.conn.execute(query)]

    def get(self, item_id: uuid.UUID) -> ReviewItemRow:
        row = self.conn.execute(
            select(*_REVIEW_COLS, self._live_task())
            .join(Hotel, Hotel.id == ReviewItem.hotel_id)
            .where(ReviewItem.id == item_id)
        ).one_or_none()
        if row is None:
            raise LookupError(f"review item {item_id} not found")
        return ReviewItemRow.model_validate(row._mapping)

    def open_for_hotel(self, hotel_id: uuid.UUID) -> list[uuid.UUID]:
        return list(
            self.conn.execute(
                select(ReviewItem.id).where(
                    ReviewItem.hotel_id == hotel_id, ReviewItem.status == ReviewStatus.OPEN
                )
            ).scalars()
        )

    def add(
        self,
        hotel_id: uuid.UUID,
        reason: ReviewReason,
        claim_id: uuid.UUID,
        detail: dict[str, JsonValue],
    ) -> uuid.UUID:
        """Open an item a person asked for (the gate's own come from its publication writes)."""
        return self.conn.execute(
            insert(ReviewItem)
            .values(hotel_id=hotel_id, reason=reason, claim_id=claim_id, detail=detail)
            .returning(ReviewItem.id)
        ).scalar_one()

    def resolve(
        self,
        item_id: uuid.UUID,
        status: ReviewStatus,
        resolved_by: str,
        note: str,
        corrected_value: JsonValue | None = None,
    ) -> bool:
        """Close an open item; False when it was already resolved (nothing written)."""
        if status is ReviewStatus.OPEN:
            raise ValueError("resolve needs a closing status")
        values: dict[str, Any] = {
            "status": status,
            "resolved_by": resolved_by,
            "resolution_note": note,
            "resolved_at": func.now(),
        }
        if corrected_value is not None:
            values["corrected_value"] = type_coerce(corrected_value, JSONB)
        return (
            self.conn.execute(
                update(ReviewItem)
                .where(ReviewItem.id == item_id, ReviewItem.status == ReviewStatus.OPEN)
                .values(**values)
            ).rowcount
            == 1
        )

    def claims(
        self, hotel_id: uuid.UUID, entity_type: EntityType, attribute: str
    ) -> list[ReviewClaim]:
        """Live claims on one field of a hotel (or of its places), with their checks."""
        query = (
            claim_query(
                Claim.id,
                Claim.entity_type,
                Claim.entity_id,
                Claim.attribute,
                Claim.value,
                Claim.status,
                Claim.confidence,
                Source.domain,
                Source.trust_tier,
                Source.url,
                Claim.snapshot_id,
                Claim.evidence_excerpt.label("excerpt"),
                AgentRun.agent_role.label("author_role"),
                Claim.asserted_by,
                AgentRun.trace_id,
            )
            .where(
                Claim.hotel_id == hotel_id,
                Claim.entity_type == entity_type,
                Claim.attribute == attribute,
                LIVE,
            )
            .order_by(Claim.created_at, Source.url, Claim.id)
        )
        claims = [ReviewClaim.model_validate(r._mapping) for r in self.conn.execute(query)]
        if not claims:
            return []
        checks: dict[uuid.UUID, list[ReviewCheck]] = {}
        checks_q = (
            check_query(
                Verification.claim_id,
                Verification.verdict,
                Verification.observed_value,
                Source.domain,
                Source.trust_tier,
                Source.url,
                Verification.evidence_excerpt.label("excerpt"),
                Verification.rationale,
                AgentRun.trace_id,
            )
            .join(AgentRun, AgentRun.id == Verification.agent_run_id)
            .where(Verification.claim_id.in_([c.id for c in claims]))
            .order_by(Verification.created_at, Source.url)
        )
        for r in self.conn.execute(checks_q):
            checks.setdefault(r.claim_id, []).append(ReviewCheck.model_validate(r._mapping))
        return [c.model_copy(update={"checks": checks.get(c.id, [])}) for c in claims]
