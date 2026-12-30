"""The gate's writes: claim status and confidence, projected columns, hotel outcome,
official-domain promotion, review rows and the decision log.

**Only `pipeline/gate.py` may import this module** (tests/test_imports.py). Keeping every
publishing write here is what makes "nothing publishes except through the gate" checkable.
It also loads what the gate decides from. The caller owns the transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from pydantic import JsonValue
from sqlalchemy import Connection, Date, Numeric, Time, func, or_, select, type_coerce, update
from sqlalchemy.dialects.postgresql import JSONB, insert

from nychotels.domain.fields import FIELDS
from nychotels.domain.models import (
    ClaimStatus,
    Decision,
    EntityStatus,
    EntityType,
    HotelStatus,
    ReviewStatus,
    SourceType,
    TaskStatus,
)
from nychotels.store.claim_query import LIVE, check_query, claim_query
from nychotels.store.gate_rows import (
    PolicyRow,
    ProjectedValues,
    PublishedHotel,
    ReviewEntry,
    StoredCheck,
    StoredClaim,
)
from nychotels.store.models import (
    AgentRun,
    Base,
    Claim,
    FieldPolicy,
    Hotel,
    NearbyPlace,
    OnboardingDecision,
    ReviewItem,
    RoomType,
    Source,
    Task,
    Verification,
    closest_station,
)


def _projected(entity: EntityType) -> tuple[str, ...]:
    """The columns the gate projects for `entity`: every FieldSpec column of that entity.
    An identity `name` is never written or cleared (hotel `name` is NOT NULL; a room's is set
    when the row is made)."""
    return tuple(
        c
        for spec in FIELDS.values()
        if spec.entity_type is entity
        for c in spec.columns
        if c != "name"
    )


def _coercer(model: type[Base], column: str) -> Callable[[Any], Any] | None:
    """How a value that arrives as JSON becomes the column's Python type, by the column type:
    `HH:MM` -> time, `YYYY-MM-DD` -> date, money (Numeric, 2 decimals) -> Decimal."""
    col_type = model.__table__.c[column].type
    if isinstance(col_type, Time):
        return lambda v: time.fromisoformat(str(v))
    if isinstance(col_type, Date):
        return lambda v: date.fromisoformat(str(v))
    if isinstance(col_type, Numeric) and col_type.scale == 2:
        return lambda v: Decimal(str(v))
    return None


# hotel columns that mirror accepted claims (derived from FIELDS)
PROJECTED_HOTEL_COLUMNS = _projected(EntityType.HOTEL)
_PLACE_COLUMNS = _projected(EntityType.NEARBY_PLACE)
_ROOM_COLUMNS = _projected(EntityType.ROOM_TYPE)
_COERCE: dict[type[Base], dict[str, Callable[[Any], Any]]] = {
    model: {c: f for c in cols if (f := _coercer(model, c)) is not None}
    for model, cols in (
        (Hotel, PROJECTED_HOTEL_COLUMNS),
        (NearbyPlace, _PLACE_COLUMNS),
        (RoomType, _ROOM_COLUMNS),
    )
}


def coerce(model: type[Base], columns: Mapping[str, Any]) -> dict[str, Any]:
    """`columns` with each present, non-NULL value converted to its column's Python type."""
    fns = _COERCE[model]
    return {c: fns[c](v) if c in fns and v is not None else v for c, v in columns.items()}


class PublicationRepo:
    def __init__(self, conn: Connection) -> None:
        self.conn = conn

    # ------------------------------------------------------------------ load
    def lock_hotel(self, hotel_id: uuid.UUID) -> HotelStatus:
        """Row lock for the rest of the transaction: one gate evaluation at a time."""
        status = self.conn.execute(
            select(Hotel.status).where(Hotel.id == hotel_id).with_for_update()
        ).scalar_one_or_none()
        if status is None:
            raise LookupError(f"hotel {hotel_id} not found")
        return status

    def policies(self) -> list[PolicyRow]:
        p = FieldPolicy
        rows = self.conn.execute(
            select(
                p.entity_type,
                p.attribute,
                p.required,
                p.min_sources,
                p.confidence_threshold,
                p.ttl_days,
                p.authority_of_record,
            ).order_by(p.entity_type, p.attribute)
        )
        return [PolicyRow.model_validate(r._mapping) for r in rows]

    def closest_station(self, hotel_id: uuid.UUID) -> uuid.UUID | None:
        """The station the hotel is judged on; None when it has none."""
        v = closest_station.c
        return self.conn.execute(
            select(v.place_id).where(v.hotel_id == hotel_id)
        ).scalar_one_or_none()

    def live_claims(self, hotel_id: uuid.UUID) -> list[StoredClaim]:
        checks: dict[uuid.UUID, list[StoredCheck]] = {}
        checks_q = (
            check_query(
                Verification.claim_id,
                Verification.verdict,
                Source.domain,
                Source.trust_tier,
                Verification.evidence_excerpt.label("excerpt"),
                Verification.created_at.label("observed_at"),
            )
            .join(Claim, Claim.id == Verification.claim_id)
            .where(Claim.hotel_id == hotel_id)
            .order_by(Source.url, Verification.created_at)
        )
        for r in self.conn.execute(checks_q):
            checks.setdefault(r.claim_id, []).append(StoredCheck.model_validate(r._mapping))
        query = (
            claim_query(
                Claim.id,
                Claim.entity_type,
                Claim.entity_id,
                Claim.attribute,
                Claim.value,
                Claim.status,
                Source.domain,
                Source.url,
                Source.trust_tier,
                Claim.evidence_excerpt.label("excerpt"),
                AgentRun.agent_role.label("author_role"),
                Claim.observed_at,
                NearbyPlace.kind.label("place_kind"),
            )
            .outerjoin(
                NearbyPlace,
                (Claim.entity_type == EntityType.NEARBY_PLACE)
                & (NearbyPlace.id == Claim.entity_id),
            )
            .where(
                Claim.hotel_id == hotel_id,
                LIVE,
            )
            .order_by(Claim.attribute, Claim.created_at, Source.url, Claim.id)
        )
        return [
            StoredClaim.model_validate({**r._mapping, "checks": checks.get(r.id, [])})
            for r in self.conn.execute(query)
        ]

    def refresh_attributes(self, hotel_id: uuid.UUID) -> tuple[set[str], set[str]]:
        """Fields touched by this hotel's refresh tasks (payload `refresh`, spec 13): those of
        live (queued/running) tasks, and those of tasks finished in the last 7 days."""
        rows = self.conn.execute(
            select(Task.status, Task.payload["refresh"]["attributes"].label("attrs")).where(
                Task.hotel_id == hotel_id,
                Task.payload.has_key("refresh"),
                or_(
                    Task.status.in_([TaskStatus.QUEUED, TaskStatus.RUNNING]),
                    Task.finished_at > func.now() - timedelta(days=7),
                ),
            )
        )
        live: set[str] = set()
        finished: set[str] = set()
        for r in rows:
            attrs = {str(a) for a in r.attrs} if isinstance(r.attrs, list) else set[str]()
            (live if r.status in (TaskStatus.QUEUED, TaskStatus.RUNNING) else finished).update(
                attrs
            )
        return live, finished

    def published_others(self, hotel_id: uuid.UUID) -> list[PublishedHotel]:
        rows = self.conn.execute(
            select(
                Hotel.id, Hotel.dedupe_key, Hotel.name, Hotel.address_line1, Hotel.lat, Hotel.lng
            )
            .where(Hotel.status == HotelStatus.PUBLISHED, Hotel.id != hotel_id)
            .order_by(Hotel.slug)
        )
        return [PublishedHotel.model_validate(r._mapping) for r in rows]

    # ------------------------------------------------------------------ write
    def promote_official(self, domain: str) -> int:
        """Mark every source of `domain` as a tier-1 official site; returns rows changed.
        A domain with no sources yet gets a row for its root URL, so the promotion persists
        for sources added later."""
        changed = self.conn.execute(
            update(Source)
            .where(Source.domain == domain)
            .values(trust_tier=1, source_type=SourceType.OFFICIAL_SITE)
        ).rowcount
        if changed == 0:
            self.conn.execute(
                insert(Source).values(
                    url=f"https://{domain}/",
                    domain=domain,
                    source_type=SourceType.OFFICIAL_SITE,
                    trust_tier=1,
                )
            )
            changed = 1
        return changed

    def set_claim(
        self,
        claim_id: uuid.UUID,
        status: ClaimStatus,
        confidence: float,
        *,
        expires_at: datetime | None = None,
        superseded_by: uuid.UUID | None = None,
    ) -> None:
        self.conn.execute(
            update(Claim)
            .where(Claim.id == claim_id)
            .values(
                status=status,
                confidence=confidence,
                expires_at=expires_at,
                superseded_by=superseded_by,
            )
        )

    def supersede_retired(self, hotel_id: uuid.UUID, winner: uuid.UUID) -> None:
        """Link claims `requeue` already retired for this field to the new accepted one."""
        won = self.conn.execute(
            select(Claim.entity_id, Claim.attribute).where(Claim.id == winner)
        ).one()
        self.conn.execute(
            update(Claim)
            .where(
                Claim.hotel_id == hotel_id,
                Claim.entity_id == won.entity_id,
                Claim.attribute == won.attribute,
                Claim.status == ClaimStatus.SUPERSEDED,
                Claim.expires_at.is_not(None),  # only ones that had been accepted
                Claim.superseded_by.is_(None),
            )
            .values(superseded_by=winner)
        )

    def project(self, hotel_id: uuid.UUID, values: ProjectedValues) -> None:
        """Write what the gate accepted: hotel columns, places, room types."""
        self.project_hotel(hotel_id, values.hotel)
        self.project_places(hotel_id, values.places, values.unverified_places)
        self.project_room_types(hotel_id, values.rooms, set(values.verified_rooms))

    def project_hotel(self, hotel_id: uuid.UUID, values: Mapping[str, Any]) -> None:
        """Set the projected columns to the accepted values; a field with none is cleared.
        `brand_id` arrives already resolved to the brand row's id (the gate does that)."""
        columns: dict[str, Any] = dict.fromkeys(PROJECTED_HOTEL_COLUMNS)
        columns |= values
        self.conn.execute(
            update(Hotel).where(Hotel.id == hotel_id).values(**coerce(Hotel, columns))
        )

    def project_places(
        self,
        hotel_id: uuid.UUID,
        values: Mapping[uuid.UUID, Mapping[str, Any]],
        unverified: frozenset[uuid.UUID],
    ) -> None:
        """Places with an accepted claim become `verified`, except those in `unverified`; the
        rest revert to `candidate`. Every projected column is cleared first."""
        self.conn.execute(
            update(NearbyPlace)
            .where(NearbyPlace.hotel_id == hotel_id)
            .values(status=EntityStatus.CANDIDATE, **dict.fromkeys(_PLACE_COLUMNS))
        )
        for place_id, columns in values.items():
            self.conn.execute(
                update(NearbyPlace)
                .where(NearbyPlace.id == place_id, NearbyPlace.hotel_id == hotel_id)
                .values(
                    status=EntityStatus.CANDIDATE
                    if place_id in unverified
                    else EntityStatus.VERIFIED,
                    **coerce(NearbyPlace, columns),
                )
            )

    def project_room_types(
        self,
        hotel_id: uuid.UUID,
        values: Mapping[uuid.UUID, Mapping[str, Any]],
        verified: set[uuid.UUID],
    ) -> None:
        """Room types hold only accepted values (spec 14): every row is cleared, then each
        accepted value is set. A type is `verified` when it is in `verified` (name and size
        accepted), else `candidate`. The identity `name` is never written or cleared."""
        self.conn.execute(
            update(RoomType)
            .where(RoomType.hotel_id == hotel_id)
            .values(status=EntityStatus.CANDIDATE, **dict.fromkeys(_ROOM_COLUMNS))
        )
        for room_id, columns in values.items():
            status = EntityStatus.VERIFIED if room_id in verified else EntityStatus.CANDIDATE
            self.conn.execute(
                update(RoomType)
                .where(RoomType.id == room_id, RoomType.hotel_id == hotel_id)
                .values(status=status, **coerce(RoomType, columns))
            )

    def set_outcome(self, hotel_id: uuid.UUID, status: HotelStatus, confidence: float) -> None:
        published_at = (
            func.coalesce(Hotel.published_at, func.now())
            if status is HotelStatus.PUBLISHED
            else None
        )
        self.conn.execute(
            update(Hotel)
            .where(Hotel.id == hotel_id)
            .values(status=status, confidence=confidence, published_at=published_at)
        )

    def sync_reviews(
        self, hotel_id: uuid.UUID, failing: list[ReviewEntry], *, rejected: bool = False
    ) -> None:
        """One open row per failing required field: update it, add it, or close it when the
        field no longer fails. Task rows (`max_retries`) are left to a person."""
        open_rows = self.conn.execute(
            select(ReviewItem.id, ReviewItem.detail["attribute"].astext.label("attribute")).where(
                ReviewItem.hotel_id == hotel_id,
                ReviewItem.status == ReviewStatus.OPEN,
                ReviewItem.task_id.is_(None),
            )
        )
        existing = {r.attribute: r.id for r in open_rows}
        for entry in failing:
            values: dict[str, Any] = {
                "reason": entry.reason,
                "claim_id": entry.claim_id,
                "detail": entry.detail,
            }
            row_id = existing.pop(entry.attribute, None)
            if row_id is None:
                self.conn.execute(insert(ReviewItem).values(hotel_id=hotel_id, **values))
            else:
                self.conn.execute(
                    update(ReviewItem).where(ReviewItem.id == row_id).values(**values)
                )
        if existing:
            self.conn.execute(
                update(ReviewItem)
                .where(ReviewItem.id.in_(existing.values()))
                .values(
                    status=ReviewStatus.REJECTED if rejected else ReviewStatus.APPROVED,
                    resolved_by="gate",
                    resolved_at=func.now(),
                )
            )

    def append_decision(
        self,
        hotel_id: uuid.UUID,
        *,
        decision: Decision,
        confidence: float,
        policy_version: str,
        claim_ids: list[uuid.UUID],
        reasons: list[JsonValue],
        pipeline_run_id: uuid.UUID | None,
        trace_id: str | None,
        decided_by: str = "gate",
    ) -> int:
        """Append the decision; returns its id (the audit trail links claim events to it)."""
        return self.conn.execute(
            insert(OnboardingDecision)
            .values(
                hotel_id=hotel_id,
                decision=decision,
                hotel_confidence=confidence,
                policy_version=policy_version,
                decided_by=decided_by,
                pipeline_run_id=pipeline_run_id,
                trace_id=trace_id,
                claim_ids=claim_ids,
                reasons=type_coerce(reasons, JSONB),
            )
            .returning(OnboardingDecision.id)
        ).scalar_one()
