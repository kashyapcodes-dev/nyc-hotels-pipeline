"""The verification gate (architecture §6): the only code that accepts a claim, projects
domain columns or publishes a hotel. There is no flag that skips it.

`evaluate(hotel_id, deps)` runs one transaction: load → `decide()` (pure, in
`pipeline/gate_decide.py`: scoring, official-domain promotion, winners, hard rejects, publish
rule) → `_apply()` through `store/publication.py`, which no other module imports.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from pydantic import JsonValue
from sqlalchemy import Connection, Engine

from nychotels.audit.context import set_context
from nychotels.domain.base import FrozenModel
from nychotels.domain.fields import get_field
from nychotels.domain.ids import canonical_json, content_hash
from nychotels.domain.models import ClaimStatus, Decision, EntityType, HotelStatus
from nychotels.harness.tracing import current_trace_id, set_attrs, span
from nychotels.pipeline.gate_decide import (
    DEFAULT_REFRESH_WINDOW_DAYS,
    Accepted,
    GateInput,
    Plan,
    decide,
)
from nychotels.pipeline.gate_decide import (
    NOT_RENEWED as NOT_RENEWED,
)
from nychotels.pipeline.gate_decide import (
    OFFICIAL_URL as OFFICIAL_URL,
)
from nychotels.settings import NeighborhoodConfig, ScoringSettings, SourcesConfig
from nychotels.store.catalog_repo import BrandRepo
from nychotels.store.gate_rows import PolicyRow, ProjectedValues
from nychotels.store.publication import PublicationRepo

# columns whose key inside a multi-column value is not the column name minus the attribute prefix
_VALUE_KEY = {"inspection_grade": "grade", "inspection_date": "date"}  # `inspection_grade` (15)

_STATUS = {
    Decision.PUBLISHED: HotelStatus.PUBLISHED,
    Decision.QUEUED_FOR_REVIEW: HotelStatus.NEEDS_REVIEW,
    Decision.REJECTED: HotelStatus.REJECTED,
}


@dataclass(frozen=True)
class GateDeps:
    engine: Engine
    scoring: ScoringSettings
    sources: SourcesConfig
    neighborhoods: Sequence[NeighborhoodConfig]
    pipeline_run_id: uuid.UUID | None = None
    refresh_window_days: int = DEFAULT_REFRESH_WINDOW_DAYS  # `[refresh] window_days` (spec 13)


class GateResult(FrozenModel):
    hotel_id: uuid.UUID
    decision: Decision
    confidence: float
    accepted: list[Accepted]
    failing: list[str]  # required fields sent to review
    promoted: str | None = None  # the official domain this run promoted to tier 1


def evaluate(hotel_id: uuid.UUID, deps: GateDeps) -> GateResult:
    """Score the hotel's live claims, decide and apply, atomically."""
    with span("stage.gate", hotel_id=str(hotel_id)) as s, deps.engine.begin() as conn:
        set_context(
            conn,
            actor="gate",
            trace_id=current_trace_id(),
            scoring_version=deps.scoring.scoring_version,
        )
        repo = PublicationRepo(conn)
        repo.lock_hotel(hotel_id)
        refreshing, refreshed = repo.refresh_attributes(hotel_id)
        inputs = GateInput(
            hotel_id=hotel_id,
            claims=repo.live_claims(hotel_id),
            station=repo.closest_station(hotel_id),
            policies=repo.policies(),
            published=repo.published_others(hotel_id),
            now=datetime.now(UTC),
            refreshing=frozenset(refreshing),
            refreshed=frozenset(refreshed - refreshing),
            window_days=deps.refresh_window_days,
        )
        plan = decide(inputs, deps.scoring, deps.sources, deps.neighborhoods)
        _apply(conn, hotel_id, plan, _policy_version(inputs.policies, deps.scoring), deps)
        set_attrs(
            s,
            decision=plan.decision.value,
            confidence=plan.confidence,
            accepted=len(plan.accepted),
            failing=",".join(r.attribute for r in plan.reviews) or None,
        )
    return GateResult(
        hotel_id=hotel_id,
        decision=plan.decision,
        confidence=plan.confidence,
        accepted=plan.accepted,
        failing=[r.attribute for r in plan.reviews if r.attribute in plan.required],
        promoted=plan.promote_domain,
    )


def _policy_version(policies: Sequence[PolicyRow], scoring: ScoringSettings) -> str:
    return content_hash(
        canonical_json(
            {
                "field_policies": [p.model_dump(mode="json") for p in policies],
                "scoring_version": scoring.scoring_version,
            }
        )
    )


def _columns(a: Accepted) -> dict[str, JsonValue]:
    """The columns an accepted value is projected to. One column takes the value; several take
    the value's keys: `geo` {lat, lng} -> lat, lng; `sq_ft` {min, max} -> sq_ft_min, sq_ft_max.
    A room's `name` is its identity (set when the row was made), never written."""
    if a.entity_type is EntityType.ROOM_TYPE and a.attribute == "name":
        return {}
    columns = get_field(a.entity_type, a.attribute).columns
    if len(columns) == 1:
        return {columns[0]: a.value}
    if not isinstance(a.value, dict):
        return {}
    return {
        c: a.value.get(c, a.value.get(_VALUE_KEY.get(c, c.removeprefix(f"{a.attribute}_"))))
        for c in columns
    }


# --------------------------------------------------------------------------- #
# apply
# --------------------------------------------------------------------------- #
def _apply(
    conn: Connection,
    hotel_id: uuid.UUID,
    plan: Plan,
    version: str,
    deps: GateDeps,
) -> None:
    repo = PublicationRepo(conn)
    # the decision goes first (same transaction, same content) so claim events can name it
    decision_id = repo.append_decision(
        hotel_id,
        decision=plan.decision,
        confidence=plan.confidence,
        policy_version=version,
        claim_ids=[a.claim_id for a in plan.accepted],
        reasons=[r.to_json() for r in plan.reasons],
        pipeline_run_id=deps.pipeline_run_id,
        trace_id=current_trace_id(),
    )
    set_context(conn, decision_id=decision_id)
    if plan.promote_domain is not None:
        repo.promote_official(plan.promote_domain)
    # losers first: at most one accepted claim per field may exist at any moment
    for u in sorted(plan.updates, key=lambda u: u.status is ClaimStatus.ACCEPTED):
        repo.set_claim(
            u.claim_id,
            u.status,
            u.confidence,
            expires_at=u.expires_at,
            superseded_by=u.superseded_by,
        )
    hotel_columns: dict[str, JsonValue] = {}
    places: dict[uuid.UUID, dict[str, JsonValue]] = {}
    rooms: dict[uuid.UUID, dict[str, JsonValue]] = {}
    for a in plan.accepted:
        repo.supersede_retired(hotel_id, a.claim_id)
        values = _columns(a)
        if a.entity_type is EntityType.HOTEL:
            hotel_columns |= values
        elif a.entity_type is EntityType.ROOM_TYPE:
            rooms.setdefault(a.entity_id, {}).update(values)
        else:
            places.setdefault(a.entity_id, {}).update(values)
    if hotel_columns.get("brand_id") is not None:  # arrives as the brand's canonical name
        hotel_columns["brand_id"] = BrandRepo(conn).id_of(str(hotel_columns["brand_id"]))
    repo.project(
        hotel_id,
        ProjectedValues(
            hotel=hotel_columns,
            places=places,
            unverified_places=frozenset(plan.unverified_places),
            rooms=rooms,
            verified_rooms=frozenset(plan.verified_rooms),
        ),
    )
    repo.set_outcome(hotel_id, _STATUS[plan.decision], plan.confidence)
    repo.sync_reviews(hotel_id, plan.reviews, rejected=plan.decision is Decision.REJECTED)
