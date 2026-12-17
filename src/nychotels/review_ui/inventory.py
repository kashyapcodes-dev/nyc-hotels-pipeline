"""Every definition of the admin dashboard (spec 3): best state, funnel stage, filters and the
overview numbers. Pure functions over `store.inventory_repo` records.

A clickable hotel number is a `Count`: its `n` is `len(matching(facts, count.filter))`, so the
list it links to always has that many rows.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import IntEnum, StrEnum

from nychotels.domain.models import (
    ClaimStatus,
    EntityStatus,
    EntityType,
    HotelStatus,
    ReviewReason,
)
from nychotels.store.inventory_repo import (
    Attribute,
    ClaimEvidence,
    HotelEvidence,
    HotelFacts,
)

NO_BATCH = "_none"  # `_` cannot occur in a seed batch name


class State(StrEnum):
    """Best state of a field, highest first."""

    ACCEPTED = "accepted"
    VERIFIED = "verified"
    CONFLICTED = "conflicted"
    INSUFFICIENT = "insufficient"
    PENDING = "pending"
    NONE = "none"  # no live claim


class Stage(IntEnum):
    """Funnel stage, in order. A hotel at a stage counts for every earlier one."""

    LOADED = 0
    CLAIMS = 1
    VERIFIED = 2
    DECIDED = 3
    PUBLISHED = 4


_LIVE_STATES = [(ClaimStatus(s.value), s) for s in State if s is not State.NONE]


def best_state(statuses: Iterable[ClaimStatus]) -> State:
    """The highest live claim status; rejected and superseded claims do not count."""
    found = set(statuses)
    return next((state for status, state in _LIVE_STATES if status in found), State.NONE)


def hotel_states(hotel: HotelFacts) -> dict[str, State]:
    """Best state of each hotel attribute."""
    return {
        attribute: best_state(statuses)
        for (entity_type, entity_id, attribute), statuses in hotel.claims.items()
        if entity_type is EntityType.HOTEL and entity_id == hotel.id
    }


def accepted_count(hotel: HotelFacts) -> int:
    """Hotel attributes whose best state is accepted."""
    return sum(state is State.ACCEPTED for state in hotel_states(hotel).values())


def stage(hotel: HotelFacts) -> Stage:
    """The deepest stage the hotel reached. Published means its status now."""
    if hotel.status is HotelStatus.PUBLISHED:
        return Stage.PUBLISHED
    if hotel.decided:
        return Stage.DECIDED
    if hotel.verified:
        return Stage.VERIFIED
    return Stage.CLAIMS if hotel.ever_claimed else Stage.LOADED


@dataclass(frozen=True)
class Filter:
    """A hotel list query. Empty fields are ignored; an unknown value matches nothing.

    `attr` and `state` select hotel attributes and apply only together. `cohort` is one of
    claims, verified, decided (stage reached) or no_rooms, no_places, no_summary (published
    hotels without one). `batch=NO_BATCH` selects hotels without a batch.
    """

    batch: str | None = None
    status: str | None = None
    attr: str | None = None
    state: str | None = None
    q: str | None = None  # part of the name, any case
    cohort: str | None = None


_REACHED = {"claims": Stage.CLAIMS, "verified": Stage.VERIFIED, "decided": Stage.DECIDED}


def _in_batch(hotel: HotelFacts, batch: str | None) -> bool:
    if not batch:
        return True
    return hotel.batch is None if batch == NO_BATCH else hotel.batch == batch


def _in_cohort(hotel: HotelFacts, cohort: str) -> bool:
    if cohort in _REACHED:
        return stage(hotel) >= _REACHED[cohort]
    lacks = {
        "no_rooms": not hotel.rooms,
        "no_places": not hotel.places,
        "no_summary": not hotel.has_summary,
    }
    return hotel.status is HotelStatus.PUBLISHED and lacks.get(cohort, False)


def matching(facts: Sequence[HotelFacts], f: Filter) -> list[HotelFacts]:
    """The hotels `f` selects, in the order given."""
    needle = (f.q or "").casefold()
    return [
        h
        for h in facts
        if _in_batch(h, f.batch)
        and (not f.status or h.status.value == f.status)
        and (not (f.attr and f.state) or hotel_states(h).get(f.attr) == f.state)
        and needle in h.name.casefold()
        and (not f.cohort or _in_cohort(h, f.cohort))
    ]


@dataclass(frozen=True)
class Count:
    """A number of hotels and the filter that lists them."""

    n: int
    filter: Filter


@dataclass(frozen=True)
class FunnelRow:
    stage: Stage
    count: Count
    pct: float | None  # of loaded, 0..100
    drop: int | None  # from the previous stage; None for the first


@dataclass(frozen=True)
class HotelRow:
    attribute: str
    required: bool
    cells: dict[State, Count]


@dataclass(frozen=True)
class EntityRow:
    attribute: str
    required: bool
    cells: dict[State, int]  # rooms or places, not hotels


@dataclass(frozen=True)
class EntityTable:
    rows: list[EntityRow]
    total: int  # rooms or places
    hotels: int  # hotels with at least one


@dataclass(frozen=True)
class Overview:
    """Every number of `/dashboard` for one batch choice. None means a zero denominator."""

    batch: str | None
    batches: list[str]  # every batch name, whatever is selected
    total: Count
    published: Count
    published_pct: float | None
    needs_review: Count
    open_reviews: int
    avg_accepted: float | None  # accepted attributes per published hotel
    hotel_attributes: int
    no_rooms: Count
    no_places: Count
    no_summary: Count
    expired_accepted: int
    total_cost: Decimal
    unassigned_cost: Decimal  # the part of total_cost tied to no hotel
    cost_per_published: Decimal | None
    funnel: list[FunnelRow]
    statuses: dict[HotelStatus, Count]
    hotel_table: list[HotelRow]
    room_table: EntityTable
    place_table: EntityTable
    summaries: int
    aspects: int
    reviews_by_reason: dict[ReviewReason, int]


def _entity_table(
    hotels: Sequence[HotelFacts], policies: Sequence[Attribute], entity_type: EntityType
) -> EntityTable:
    owned = [(h, h.rooms if entity_type is EntityType.ROOM_TYPE else h.places) for h in hotels]
    rows: list[EntityRow] = []
    for p in policies:
        if p.entity_type is not entity_type:
            continue
        states = Counter(
            best_state(h.claims.get((entity_type, entity_id, p.attribute), ()))
            for h, ids in owned
            for entity_id in ids
        )
        rows.append(EntityRow(p.attribute, p.required, {s: states[s] for s in State}))
    return EntityTable(
        rows,
        total=sum(len(ids) for _, ids in owned),
        hotels=sum(bool(ids) for _, ids in owned),
    )


def overview(
    facts: Sequence[HotelFacts],
    policies: Sequence[Attribute],
    batch: str | None = None,
    *,
    unassigned_cost: Decimal = Decimal(0),
) -> Overview:
    """The overview of the hotels in `batch` (all when empty). `unassigned_cost` belongs to no
    batch, so it is part of the total only when all hotels are selected."""
    base = Filter(batch=batch or None)
    hotels = matching(facts, base)
    untied = Decimal(0) if base.batch else unassigned_cost

    def count(**narrow: str) -> Count:
        narrowed = replace(base, **narrow)
        return Count(len(matching(hotels, narrowed)), narrowed)

    total = count()
    published = count(status=HotelStatus.PUBLISHED.value)

    funnel: list[FunnelRow] = []
    cohorts = {reached: name for name, reached in _REACHED.items()}
    for s in Stage:
        if s is Stage.LOADED:
            c = total
        elif s is Stage.PUBLISHED:
            c = published
        else:
            c = count(cohort=cohorts[s])
        funnel.append(
            FunnelRow(
                s,
                c,
                pct=100 * c.n / total.n if total.n else None,
                drop=funnel[-1].count.n - c.n if funnel else None,
            )
        )

    hotel_table = [
        HotelRow(
            p.attribute,
            p.required,
            {s: count(attr=p.attribute, state=s.value) for s in State},
        )
        for p in policies
        if p.entity_type is EntityType.HOTEL
    ]
    accepted = sum(accepted_count(h) for h in matching(hotels, published.filter))
    reasons: Counter[ReviewReason] = Counter()
    for h in hotels:
        reasons.update(h.open_reviews)
    total_cost = sum((h.cost_usd for h in hotels), untied)

    return Overview(
        batch=base.batch,
        batches=sorted({h.batch for h in facts if h.batch}),
        total=total,
        published=published,
        published_pct=100 * published.n / total.n if total.n else None,
        needs_review=count(status=HotelStatus.NEEDS_REVIEW.value),
        open_reviews=reasons.total(),
        avg_accepted=accepted / published.n if published.n else None,
        hotel_attributes=len(hotel_table),
        no_rooms=count(cohort="no_rooms"),
        no_places=count(cohort="no_places"),
        no_summary=count(cohort="no_summary"),
        expired_accepted=sum(h.expired_accepted for h in hotels),
        total_cost=total_cost,
        unassigned_cost=untied,
        cost_per_published=total_cost / published.n if published.n else None,
        funnel=funnel,
        statuses={s: count(status=s.value) for s in HotelStatus},
        hotel_table=hotel_table,
        room_table=_entity_table(hotels, policies, EntityType.ROOM_TYPE),
        place_table=_entity_table(hotels, policies, EntityType.NEARBY_PLACE),
        summaries=sum(h.has_summary for h in hotels),
        aspects=sum(h.has_aspects for h in hotels),
        reviews_by_reason=dict(reasons),
    )


@dataclass(frozen=True)
class FieldState:
    """One hotel attribute on the hotel page. `accepted` holds the accepted claim, if any."""

    attribute: str
    required: bool
    state: State
    accepted: ClaimEvidence | None


def hotel_fields(hotel: HotelEvidence, policies: Sequence[Attribute]) -> list[FieldState]:
    """Best state and accepted value of each hotel attribute of the catalogue."""
    found: list[FieldState] = []
    for p in policies:
        if p.entity_type is not EntityType.HOTEL:
            continue
        claims = [c for c in hotel.claims if c.entity_id == hotel.id and c.attribute == p.attribute]
        accepted = next((c for c in claims if c.status is ClaimStatus.ACCEPTED), None)
        state = best_state(c.status for c in claims)
        found.append(FieldState(p.attribute, p.required, state, accepted))
    return found


@dataclass(frozen=True)
class ClaimGroup:
    """The claims on one attribute of one entity."""

    entity: str  # "Hotel", "Room <name>" or "<kind> <name>"; rejected ones say so
    attribute: str
    claims: list[ClaimEvidence]


def claim_groups(hotel: HotelEvidence) -> list[ClaimGroup]:
    """Every claim of the hotel: its own first, then by room and by place."""

    def label(name: str, status: EntityStatus) -> str:
        return f"{name} (rejected)" if status is EntityStatus.REJECTED else name

    entities = {hotel.id: "Hotel"}
    entities |= {r.id: label(f"Room {r.name}", r.status) for r in hotel.rooms}
    entities |= {p.id: label(f"{p.kind.value} {p.name}", p.status) for p in hotel.places}
    grouped: defaultdict[tuple[uuid.UUID, str], list[ClaimEvidence]] = defaultdict(list)
    for c in hotel.claims:
        grouped[c.entity_id, c.attribute].append(c)
    order = list(entities)
    # a claim on an entity with no row (nothing enforces one) is listed last, by its id
    rank = {key: order.index(key[0]) if key[0] in entities else len(order) for key in grouped}
    return [
        ClaimGroup(
            entities.get(entity_id, str(entity_id)), attribute, grouped[entity_id, attribute]
        )
        for entity_id, attribute in sorted(grouped, key=lambda k: (rank[k], str(k[0]), k[1]))
    ]
