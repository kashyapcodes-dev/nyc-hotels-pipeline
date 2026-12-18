"""Reads behind the admin dashboard (spec 3): one fact record per hotel, and everything
held about a single one. SELECT only.

Records hold raw facts; what they mean (best state, funnel stage, filters) is defined in
`review_ui/inventory.py`. Every function takes an open Connection; the caller owns the
transaction, which should be `REPEATABLE READ` so one page's numbers agree.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import JsonValue
from sqlalchemy import Connection, Select, func, select

from nychotels.domain.aspects import ThemeAspect
from nychotels.domain.base import FrozenModel
from nychotels.domain.models import (
    ClaimStatus,
    Decision,
    EntityStatus,
    EntityType,
    HotelStatus,
    PlaceKind,
    ReviewReason,
    ReviewStatus,
    SummaryStatus,
    Verdict,
)
from nychotels.store.claim_query import check_query, claim_query
from nychotels.store.models import (
    AgentRun,
    Claim,
    FieldPolicy,
    Hotel,
    HotelSummary,
    NearbyPlace,
    OnboardingDecision,
    ReviewAspect,
    ReviewItem,
    RoomType,
    Source,
    Verification,
)
from nychotels.store.observation_repo import AspectRepo
from nychotels.store.review_repo import ReviewItemRow, ReviewRepo
from nychotels.store.summary_repo import SummaryDetail, SummaryRepo

ClaimKey = tuple[EntityType, uuid.UUID, str]  # entity type, entity id, attribute


class Attribute(FrozenModel):
    """One row of `evidence.field_policies`."""

    entity_type: EntityType
    attribute: str
    required: bool


class HotelFacts(FrozenModel):
    """What the database holds about one hotel.

    `claims` has the statuses, retired ones included, per field. Every hotel attribute of the
    catalogue has a key for the hotel itself, empty when nothing was ever claimed. `rooms`
    and `places` are the ones not `rejected`.
    """

    id: uuid.UUID
    name: str
    batch: str | None
    status: HotelStatus
    updated_at: datetime  # latest change to the hotel or one of its claims
    claims: dict[ClaimKey, frozenset[ClaimStatus]]
    ever_claimed: bool
    verified: bool  # any claim has a verification
    decided: bool  # the gate or a reviewer recorded a decision
    rooms: frozenset[uuid.UUID]
    places: frozenset[uuid.UUID]
    has_summary: bool  # a published summary
    has_aspects: bool
    open_reviews: dict[ReviewReason, int]
    expired_accepted: int
    cost_usd: Decimal


def read_policies(conn: Connection) -> list[Attribute]:
    """Every attribute of the catalogue, required ones first within each entity type."""
    query = select(FieldPolicy.entity_type, FieldPolicy.attribute, FieldPolicy.required).order_by(
        FieldPolicy.entity_type, FieldPolicy.required.desc(), FieldPolicy.attribute
    )
    return [Attribute.model_validate(r._mapping) for r in conn.execute(query)]


def read_unassigned_cost(conn: Connection) -> Decimal:
    """Cost of the agent runs tied to no hotel (e.g. retro)."""
    query = select(func.coalesce(func.sum(AgentRun.cost_usd), 0)).where(AgentRun.hotel_id.is_(None))
    return conn.execute(query).scalar_one()


def _by_hotel(conn: Connection, query: Select[*tuple[Any, ...]]) -> dict[uuid.UUID, list[Any]]:
    """Rows grouped by their first column, the hotel id."""
    grouped: defaultdict[uuid.UUID, list[Any]] = defaultdict(list)
    for row in conn.execute(query):
        grouped[row[0]].append(row)
    return grouped


def _ids(conn: Connection, query: Select[*tuple[Any, ...]]) -> set[uuid.UUID]:
    return set(conn.execute(query).scalars())


def _statuses(rows: Iterable[Any]) -> dict[ClaimKey, frozenset[ClaimStatus]]:
    found: defaultdict[ClaimKey, set[ClaimStatus]] = defaultdict(set)
    for r in rows:
        found[r.entity_type, r.entity_id, r.attribute].add(r.status)
    return {key: frozenset(statuses) for key, statuses in found.items()}


def read_hotels(conn: Connection) -> list[HotelFacts]:
    """Every hotel, ordered by name."""
    fields = [p.attribute for p in read_policies(conn) if p.entity_type is EntityType.HOTEL]
    claims = _by_hotel(
        conn,
        select(
            Claim.hotel_id, Claim.entity_type, Claim.entity_id, Claim.attribute, Claim.status
        ).distinct(),
    )
    claim_updates = dict(
        conn.execute(
            select(Claim.hotel_id, func.max(Claim.updated_at)).group_by(Claim.hotel_id)
        ).all()
    )
    expired = dict(
        conn.execute(
            select(Claim.hotel_id, func.count())
            .where(Claim.status == ClaimStatus.ACCEPTED, Claim.expires_at <= func.now())
            .group_by(Claim.hotel_id)
        ).all()
    )
    verified = _ids(
        conn,
        select(Claim.hotel_id).join(Verification, Verification.claim_id == Claim.id).distinct(),
    )
    decided = _ids(conn, select(OnboardingDecision.hotel_id).distinct())
    rooms = _by_hotel(
        conn,
        select(RoomType.hotel_id, RoomType.id).where(RoomType.status != EntityStatus.REJECTED),
    )
    places = _by_hotel(
        conn,
        select(NearbyPlace.hotel_id, NearbyPlace.id).where(
            NearbyPlace.status != EntityStatus.REJECTED
        ),
    )
    summarized = _ids(
        conn,
        select(HotelSummary.hotel_id).where(HotelSummary.status == SummaryStatus.PUBLISHED),
    )
    with_aspects = _ids(conn, select(ReviewAspect.hotel_id).distinct())
    reviews = _by_hotel(
        conn,
        select(ReviewItem.hotel_id, ReviewItem.reason, func.count().label("n"))
        .where(ReviewItem.status == ReviewStatus.OPEN, ReviewItem.hotel_id.is_not(None))
        .group_by(ReviewItem.hotel_id, ReviewItem.reason),
    )
    costs: dict[uuid.UUID | None, Decimal] = dict(
        conn.execute(
            select(AgentRun.hotel_id, func.sum(AgentRun.cost_usd)).group_by(AgentRun.hotel_id)
        ).all()
    )

    found: list[HotelFacts] = []
    query = select(Hotel.id, Hotel.name, Hotel.seed_batch, Hotel.status, Hotel.updated_at).order_by(
        Hotel.name, Hotel.id
    )
    for h in conn.execute(query):
        statuses = _statuses(claims.get(h.id, []))
        for attribute in fields:
            statuses.setdefault((EntityType.HOTEL, h.id, attribute), frozenset())
        found.append(
            HotelFacts(
                id=h.id,
                name=h.name,
                batch=h.seed_batch,
                status=h.status,
                updated_at=max(h.updated_at, claim_updates.get(h.id, h.updated_at)),
                claims=statuses,
                ever_claimed=h.id in claims,
                verified=h.id in verified,
                decided=h.id in decided,
                rooms=frozenset(r.id for r in rooms.get(h.id, [])),
                places=frozenset(r.id for r in places.get(h.id, [])),
                has_summary=h.id in summarized,
                has_aspects=h.id in with_aspects,
                open_reviews={r.reason: r.n for r in reviews.get(h.id, [])},
                expired_accepted=expired.get(h.id, 0),
                cost_usd=costs.get(h.id, Decimal(0)),
            )
        )
    return found


class CheckEvidence(FrozenModel):
    """One verification of a claim. The page fields are None when it had no evidence page."""

    claim_id: uuid.UUID
    verdict: Verdict
    rationale: str
    url: str | None
    excerpt: str | None


class ClaimEvidence(FrozenModel):
    """One claim, whatever its status, with its page and checks."""

    id: uuid.UUID
    entity_type: EntityType
    entity_id: uuid.UUID
    attribute: str
    value: JsonValue
    status: ClaimStatus
    url: str
    excerpt: str
    checks: list[CheckEvidence]


class DecisionEvidence(FrozenModel):
    """One gate or reviewer decision."""

    decision: Decision
    hotel_confidence: Decimal
    policy_version: str
    decided_by: str
    reasons: list[JsonValue]
    created_at: datetime


class Room(FrozenModel):
    id: uuid.UUID
    name: str
    status: EntityStatus


class Place(FrozenModel):
    id: uuid.UUID
    kind: PlaceKind
    name: str
    status: EntityStatus
    walk_minutes: int | None


class HotelEvidence(FrozenModel):
    """Everything held about one hotel, retired claims and rejected rooms and places included."""

    id: uuid.UUID
    name: str
    batch: str | None
    status: HotelStatus
    claims: list[ClaimEvidence]  # by attribute, oldest first
    decisions: list[DecisionEvidence]  # oldest first
    rooms: list[Room]
    places: list[Place]
    summary: SummaryDetail | None  # the published one
    aspects: list[ThemeAspect]
    open_items: list[ReviewItemRow]
    cost_usd: Decimal


def _claim_evidence(conn: Connection, hotel_id: uuid.UUID) -> list[ClaimEvidence]:
    checks: defaultdict[uuid.UUID, list[CheckEvidence]] = defaultdict(list)
    query = (
        check_query(
            Verification.claim_id,
            Verification.verdict,
            Verification.rationale,
            Source.url,
            Verification.evidence_excerpt.label("excerpt"),
        )
        .join(Claim, Claim.id == Verification.claim_id)
        .where(Claim.hotel_id == hotel_id)
        .order_by(Verification.created_at, Verification.id)
    )
    for row in conn.execute(query):
        check = CheckEvidence.model_validate(row._mapping)
        checks[check.claim_id].append(check)
    query = (
        claim_query(
            Claim.id,
            Claim.entity_type,
            Claim.entity_id,
            Claim.attribute,
            Claim.value,
            Claim.status,
            Source.url,
            Claim.evidence_excerpt.label("excerpt"),
        )
        .where(Claim.hotel_id == hotel_id)
        .order_by(Claim.attribute, Claim.created_at, Claim.id)
    )
    return [
        ClaimEvidence.model_validate({**row._mapping, "checks": checks.get(row.id, [])})
        for row in conn.execute(query)
    ]


def read_hotel(conn: Connection, hotel_id: uuid.UUID) -> HotelEvidence | None:
    """The hotel's evidence, or None if there is no such hotel."""
    hotel = conn.execute(
        select(Hotel.id, Hotel.name, Hotel.seed_batch.label("batch"), Hotel.status).where(
            Hotel.id == hotel_id
        )
    ).one_or_none()
    if hotel is None:
        return None
    decisions = conn.execute(
        select(
            OnboardingDecision.decision,
            OnboardingDecision.hotel_confidence,
            OnboardingDecision.policy_version,
            OnboardingDecision.decided_by,
            OnboardingDecision.reasons,
            OnboardingDecision.created_at,
        )
        .where(OnboardingDecision.hotel_id == hotel_id)
        .order_by(OnboardingDecision.id)
    )
    rooms = conn.execute(
        select(RoomType.id, RoomType.name, RoomType.status)
        .where(RoomType.hotel_id == hotel_id)
        .order_by(RoomType.name)
    )
    places = conn.execute(
        select(
            NearbyPlace.id,
            NearbyPlace.kind,
            NearbyPlace.name,
            NearbyPlace.status,
            NearbyPlace.walk_minutes,
        )
        .where(NearbyPlace.hotel_id == hotel_id)
        .order_by(NearbyPlace.kind, NearbyPlace.name)
    )
    cost = select(func.coalesce(func.sum(AgentRun.cost_usd), 0)).where(
        AgentRun.hotel_id == hotel_id
    )
    return HotelEvidence.model_validate(
        {
            **hotel._mapping,
            "claims": _claim_evidence(conn, hotel_id),
            "decisions": [DecisionEvidence.model_validate(r._mapping) for r in decisions],
            "rooms": [Room.model_validate(r._mapping) for r in rooms],
            "places": [Place.model_validate(r._mapping) for r in places],
            "summary": SummaryRepo(conn).published(hotel_id),
            "aspects": AspectRepo(conn).for_hotel(hotel_id),
            "open_items": [i for i in ReviewRepo(conn).open_items() if i.hotel_id == hotel_id],
            "cost_usd": conn.execute(cost).scalar_one(),
        }
    )
