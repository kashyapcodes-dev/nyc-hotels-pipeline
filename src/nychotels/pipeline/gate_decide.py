"""The gate's decision (architecture §6), pure: claims, policies and the other published
hotels in, a `Plan` out. No database, no clock, no writes; `pipeline/gate.py` loads the input
and applies the plan.

`decide` is a short pipeline of named steps, each testable alone:

1. `_scored`: score every claim; an official URL about to be accepted promotes its domain to
   tier 1 and the other claims are re-scored.
2. `_winners`: per field, the best acceptable claim; optional ones whose refresh ended
   unrenewed are dropped (spec 13).
3. `_required_fields`: the fields whose failure keeps the hotel from publishing (the hotel's
   own, plus the subway station's).
4. `RULES`: hard rejects, judged on accepted values only. Any one rejects the hotel.
5. `_reasons` / `_reviews`: why each field was accepted or not, and who must look.
6. `_updates`: the claim status, confidence and expiry to write.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from pydantic import JsonValue

from nychotels.domain.base import FrozenModel
from nychotels.domain.fields import get_field
from nychotels.domain.gate_reason import (
    FieldReason,
    GateReason,
    PromotedReason,
    RejectReason,
    UnacceptedReason,
)
from nychotels.domain.geo import haversine_m
from nychotels.domain.ids import canonical_json, dedupe_key
from nychotels.domain.models import (
    ClaimStatus,
    Decision,
    EntityType,
    Geo,
    PlaceKind,
    ReviewReason,
    SourceType,
)
from nychotels.domain.text import normalize_text, registrable_domain
from nychotels.pipeline.scoring import (
    Evidence,
    Score,
    ScoringClaim,
    clock_start,
    hotel_confidence,
    score,
)
from nychotels.settings import NeighborhoodConfig, ScoringSettings, SourcesConfig
from nychotels.sources.neighborhoods import neighborhood_for
from nychotels.store.gate_rows import PolicyRow, PublishedHotel, ReviewEntry, StoredClaim

NO_CLAIM = "no_claim"
OUTSIDE_AREA = "outside_area"
DUPLICATE = "duplicate"
PROMOTED = "official_domain_promoted"
NOT_RENEWED = "refresh_not_renewed"  # spec 13: optional field dropped after a failed refresh
OFFICIAL_URL = "official_url"
ROOM_VERIFIED_FACTS = frozenset({"name", "sq_ft"})  # a room type is `verified` with both accepted
DUPLICATE_RADIUS_M = 25.0
DEFAULT_REFRESH_WINDOW_DAYS = 14  # `[refresh] window_days` (spec 13); the one default
# words that say nothing about which hotel a name means
GENERIC_NAME_WORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "at",
        "by",
        "hotel",
        "hotels",
        "inn",
        "manhattan",
        "new",
        "ny",
        "nyc",
        "of",
        "suites",
        "the",
        "york",
    ]
)

type _Key = tuple[EntityType, uuid.UUID, str]  # one field of one entity
type _Policies = dict[tuple[EntityType, str], PolicyRow]


class GateInput(FrozenModel):
    hotel_id: uuid.UUID
    claims: list[StoredClaim]
    policies: list[PolicyRow]
    published: list[PublishedHotel]  # the other published hotels
    now: datetime
    # spec 13: fields with a live refresh task (stale penalty deferred), and fields whose
    # refresh task finished in the last 7 days (an optional one left unrenewed is dropped)
    refreshing: frozenset[str] = frozenset()
    refreshed: frozenset[str] = frozenset()
    window_days: int = DEFAULT_REFRESH_WINDOW_DAYS


class ClaimUpdate(FrozenModel):
    claim_id: uuid.UUID
    status: ClaimStatus
    confidence: float
    expires_at: datetime | None = None
    superseded_by: uuid.UUID | None = None


class Accepted(FrozenModel):
    entity_type: EntityType
    entity_id: uuid.UUID
    attribute: str
    value: JsonValue
    claim_id: uuid.UUID


class Plan(FrozenModel):
    """Everything `apply` writes."""

    decision: Decision
    confidence: float
    updates: list[ClaimUpdate]
    accepted: list[Accepted]
    promote_domain: str | None
    verified_rooms: list[uuid.UUID]  # room types with name and size accepted (spec 14)
    reviews: list[ReviewEntry]
    required: list[str]  # the fields whose failure keeps the hotel from publishing
    reasons: list[GateReason]


@dataclass(frozen=True)
class _Scored:
    claims: list[StoredClaim]  # tier-boosted when a domain was promoted
    scores: dict[uuid.UUID, Score]
    promote: str | None


@dataclass(frozen=True)
class _Required:
    """The fields that must be accepted to publish, each with its winner (None = failed).
    `entity` is None for a station-less hotel."""

    fields: list[tuple[EntityType, uuid.UUID | None, str]]
    winners: list[StoredClaim | None]
    hotel: list[str]
    place: list[str]


# --------------------------------------------------------------------------- #
# decide
# --------------------------------------------------------------------------- #
def decide(
    inp: GateInput,
    scoring: ScoringSettings,
    sources: SourcesConfig,
    neighborhoods: Sequence[NeighborhoodConfig],
) -> Plan:
    policies = {(p.entity_type, p.attribute): p for p in inp.policies}
    scored = _scored(inp, policies, scoring, sources)
    claims, scores = scored.claims, scored.scores
    groups = _groups(claims)
    winners = _winners(groups, scores, policies)
    confirmations = _confirmations(claims)
    unrenewed = _unrenewed(winners, policies, inp, confirmations)
    for key in unrenewed:
        del winners[key]
    dropped = {c.id: c for c in unrenewed.values()}

    required = _required_fields(inp, groups, winners, claims)
    rejects = _hard_rejects(winners, inp.published, neighborhoods)
    if rejects:
        decision = Decision.REJECTED
    elif all(w is not None for w in required.winners):
        decision = Decision.PUBLISHED
    else:
        decision = Decision.QUEUED_FOR_REVIEW
    # a rejected hotel accepts nothing and promotes nothing
    promote = None if rejects else scored.promote
    to_apply = dict[_Key, StoredClaim]() if rejects else winners

    hotel = {k[2]: c for k, c in winners.items() if k[0] is EntityType.HOTEL}
    judged = [
        _required_reason(required, i, groups, scores, policies) for i in range(len(required.fields))
    ]
    reasons = _reasons(
        rejects, promote, dropped, required, judged, groups, winners, scores, policies
    )
    reviews = (
        _reviews(inp, required, judged, groups, scores, policies, hotel)
        if decision is Decision.QUEUED_FOR_REVIEW
        else []
    )
    return Plan(
        decision=decision,
        confidence=hotel_confidence(
            [None if w is None else scores[w.id].confidence for w in required.winners]
        ),
        updates=_updates(claims, scores, to_apply, dropped, policies, confirmations),
        accepted=[
            Accepted(
                entity_type=c.entity_type,
                entity_id=c.entity_id,
                attribute=c.attribute,
                value=c.value,
                claim_id=c.id,
            )
            for c in to_apply.values()
        ],
        promote_domain=promote,
        verified_rooms=_verified_rooms(to_apply),
        reviews=reviews,
        required=required.hotel + required.place,
        reasons=reasons,
    )


def _scored(
    inp: GateInput, policies: _Policies, scoring: ScoringSettings, sources: SourcesConfig
) -> _Scored:
    """Score the claims. An accepted official URL makes its domain tier 1 before the other
    fields are scored."""
    claims = inp.claims
    scores = _score(claims, policies, inp.now, scoring, inp.refreshing)
    promote = _promotable(claims, scores, policies, sources)
    if promote is not None:
        claims = [_boost(c, promote) for c in claims]
        boosted = _score(claims, policies, inp.now, scoring, inp.refreshing)
        for c in claims:  # the URL claim never benefits from its own promotion
            if c.attribute != OFFICIAL_URL:
                scores[c.id] = boosted[c.id]
    return _Scored(claims, scores, promote)


def _groups(claims: Sequence[StoredClaim]) -> dict[_Key, list[StoredClaim]]:
    groups: dict[_Key, list[StoredClaim]] = {}
    for c in claims:
        groups.setdefault((c.entity_type, c.entity_id, c.attribute), []).append(c)
    return groups


def _winners(
    groups: dict[_Key, list[StoredClaim]],
    scores: dict[uuid.UUID, Score],
    policies: _Policies,
) -> dict[_Key, StoredClaim]:
    """Per field, the best claim that clears its policy."""
    winners: dict[_Key, StoredClaim] = {}
    for key, group in groups.items():
        policy = policies[(key[0], key[2])]
        ok = [c for c in group if _acceptable(c, scores[c.id], policy)]
        if ok:
            winners[key] = min(ok, key=lambda c: _rank(c, scores[c.id]))
    return winners


def _required_fields(
    inp: GateInput,
    groups: dict[_Key, list[StoredClaim]],
    winners: dict[_Key, StoredClaim],
    claims: Sequence[StoredClaim],
) -> _Required:
    hotel = [p.attribute for p in inp.policies if p.required and p.entity_type is EntityType.HOTEL]
    place = [
        p.attribute for p in inp.policies if p.required and p.entity_type is EntityType.NEARBY_PLACE
    ]
    station = _station(groups, winners, place, _subway_places(claims))
    fields: list[tuple[EntityType, uuid.UUID | None, str]] = []
    fields.extend((EntityType.HOTEL, inp.hotel_id, a) for a in hotel)
    fields.extend((EntityType.NEARBY_PLACE, station, a) for a in place)
    return _Required(
        fields=fields,
        winners=[None if e is None else winners.get((t, e, a)) for t, e, a in fields],
        hotel=hotel,
        place=place,
    )


def _required_reason(
    req: _Required,
    index: int,
    groups: dict[_Key, list[StoredClaim]],
    scores: dict[uuid.UUID, Score],
    policies: _Policies,
) -> tuple[FieldReason, list[StoredClaim]]:
    etype, entity, attribute = req.fields[index]
    winner = req.winners[index]
    group = [] if entity is None else groups.get((etype, entity, attribute), [])
    reason = _reason(
        etype,
        attribute,
        group,
        winner,
        scores,
        policies[(etype, attribute)],
        "accepted" if winner else "failed",
    )
    return reason, group


def _reasons(
    rejects: Sequence[RejectReason],
    promote: str | None,
    dropped: dict[uuid.UUID, StoredClaim],
    required: _Required,
    judged: list[tuple[FieldReason, list[StoredClaim]]],
    groups: dict[_Key, list[StoredClaim]],
    winners: dict[_Key, StoredClaim],
    scores: dict[uuid.UUID, Score],
    policies: _Policies,
) -> list[GateReason]:
    """The audit trail, in order: hard rejects, promotion, unrenewed drops, the required
    fields, then every other field that has claims (places excepted)."""
    reasons: list[GateReason] = list(rejects)
    if promote is not None:
        reasons.append(PromotedReason(rule_id=PROMOTED, domain=promote))
    for c in dropped.values():
        reasons.append(
            UnacceptedReason(
                entity_type=c.entity_type.value,
                attribute=c.attribute,
                rule_id=NOT_RENEWED,
                claim_id=c.id,
            )
        )
    reported: set[tuple[EntityType, str]] = set()
    for (etype, _entity, attribute), (reason, _group) in zip(required.fields, judged, strict=True):
        reasons.append(reason)
        reported.add((etype, attribute))
    for (etype, entity, attribute), group in groups.items():
        if (etype, attribute) in reported or (etype is EntityType.NEARBY_PLACE):
            continue
        if any(c.id in dropped for c in group):
            continue
        winner = winners.get((etype, entity, attribute))
        reasons.append(
            _reason(
                etype,
                attribute,
                group,
                winner,
                scores,
                policies[(etype, attribute)],
                "accepted" if winner else "optional_not_accepted",
            )
        )
    return reasons


def _reviews(
    inp: GateInput,
    required: _Required,
    judged: list[tuple[FieldReason, list[StoredClaim]]],
    groups: dict[_Key, list[StoredClaim]],
    scores: dict[uuid.UUID, Score],
    policies: _Policies,
    hotel: dict[str, StoredClaim],
) -> list[ReviewEntry]:
    """Review items for a hotel waiting on a person: each failed required field, then the
    official URL (optional, so it never blocks publishing; accepting it promotes the hotel's
    own domain)."""
    reviews: list[ReviewEntry] = []
    for (_etype, _entity, attribute), winner, (reason, group) in zip(
        required.fields, required.winners, judged, strict=True
    ):
        if winner is None:
            reviews.append(_review(attribute, group, scores, reason))
    if OFFICIAL_URL not in hotel and OFFICIAL_URL not in required.hotel:
        group = groups.get((EntityType.HOTEL, inp.hotel_id, OFFICIAL_URL), [])
        policy = policies[(EntityType.HOTEL, OFFICIAL_URL)]
        reason = _reason(EntityType.HOTEL, OFFICIAL_URL, group, None, scores, policy, "failed")
        reviews.append(
            _review(OFFICIAL_URL, group, scores, reason)
            if group
            else _missing(OFFICIAL_URL, reason)
        )
    return reviews


def _updates(
    claims: Sequence[StoredClaim],
    scores: dict[uuid.UUID, Score],
    to_apply: dict[_Key, StoredClaim],
    dropped: dict[uuid.UUID, StoredClaim],
    policies: _Policies,
    confirmations: dict[uuid.UUID, list[Evidence]],
) -> list[ClaimUpdate]:
    """Each claim's next status: winners accepted, a replaced accepted claim superseded, an
    unrenewed one superseded, the rest as scored."""
    accepted_ids = {c.id for c in to_apply.values()}
    updates: list[ClaimUpdate] = []
    for c in claims:
        s = scores[c.id]
        new = to_apply.get((c.entity_type, c.entity_id, c.attribute))
        if c.id in accepted_ids:
            update = ClaimUpdate(
                claim_id=c.id,
                status=ClaimStatus.ACCEPTED,
                confidence=s.confidence,
                expires_at=_expires(c, policies, confirmations),
            )
        elif c.status is ClaimStatus.ACCEPTED and new is not None:
            update = ClaimUpdate(
                claim_id=c.id,
                status=ClaimStatus.SUPERSEDED,
                confidence=s.confidence,
                expires_at=_expires(c, policies, confirmations),
                superseded_by=new.id,
            )
        elif c.id in dropped:  # an optional field whose refresh ended unrenewed
            update = ClaimUpdate(
                claim_id=c.id,
                status=ClaimStatus.SUPERSEDED,
                confidence=s.confidence,
                expires_at=_expires(c, policies, confirmations),
            )
        else:
            update = ClaimUpdate(claim_id=c.id, status=s.status, confidence=s.confidence)
        updates.append(update)
    return updates


def _verified_rooms(to_apply: dict[_Key, StoredClaim]) -> list[uuid.UUID]:
    room_facts: dict[uuid.UUID, set[str]] = {}
    for etype, entity, attribute in to_apply:
        if etype is EntityType.ROOM_TYPE:
            room_facts.setdefault(entity, set()).add(attribute)
    return sorted(r for r, facts in room_facts.items() if facts >= ROOM_VERIFIED_FACTS)


# --------------------------------------------------------------------------- #
# hard rejects
# --------------------------------------------------------------------------- #
type Rule = Callable[
    [dict[str, StoredClaim], Sequence[PublishedHotel], Sequence[NeighborhoodConfig]],
    RejectReason | None,
]


def _hotel_geo(hotel: dict[str, StoredClaim]) -> Geo | None:
    if "geo" not in hotel:
        return None
    return get_field(EntityType.HOTEL, "geo").parse(hotel["geo"].value)


def _outside_area(
    hotel: dict[str, StoredClaim],
    _published: Sequence[PublishedHotel],
    neighborhoods: Sequence[NeighborhoodConfig],
) -> RejectReason | None:
    geo = _hotel_geo(hotel)
    if geo is None:
        return None
    match = neighborhood_for(geo.lat, geo.lng, neighborhoods)
    active = {n.slug for n in neighborhoods if n.active}
    if match is None or match.slug not in active:
        return RejectReason(rule_id=OUTSIDE_AREA)
    return None


def similar_names(a: str, b: str) -> bool:
    """Half or more of the shorter name's telling words are shared."""
    x = set(normalize_text(a).split()) - GENERIC_NAME_WORDS
    y = set(normalize_text(b).split()) - GENERIC_NAME_WORDS
    return bool(x and y) and len(x & y) * 2 >= min(len(x), len(y))


def _duplicate(
    hotel: dict[str, StoredClaim],
    published: Sequence[PublishedHotel],
    _neighborhoods: Sequence[NeighborhoodConfig],
) -> RejectReason | None:
    if "name" not in hotel:
        return None
    name = str(hotel["name"].value)
    address = str(hotel["address_line1"].value) if "address_line1" in hotel else None
    geo = _hotel_geo(hotel)
    key = None if address is None else dedupe_key(name, address)
    for other in published:
        same_key = key is not None and key in (
            other.dedupe_key,
            dedupe_key(other.name, other.address_line1 or ""),
        )
        nearby = (
            geo is not None
            and other.lat is not None
            and other.lng is not None
            and haversine_m(geo, Geo(lat=other.lat, lng=other.lng)) <= DUPLICATE_RADIUS_M
            and similar_names(name, other.name)
        )
        if same_key or nearby:
            return RejectReason(rule_id=DUPLICATE, of=other.id)
    return None


RULES: list[Rule] = [_outside_area, _duplicate]  # judged in this order; reasons keep it


def _hard_rejects(
    winners: dict[_Key, StoredClaim],
    published: Sequence[PublishedHotel],
    neighborhoods: Sequence[NeighborhoodConfig],
) -> list[RejectReason]:
    """Judged on accepted values only: an unproven value cannot reject a hotel."""
    hotel = {k[2]: c for k, c in winners.items() if k[0] is EntityType.HOTEL}
    found = (rule(hotel, published, neighborhoods) for rule in RULES)
    return [r for r in found if r is not None]


# --------------------------------------------------------------------------- #
# scoring helpers
# --------------------------------------------------------------------------- #
def _evidence(c: StoredClaim) -> list[Evidence]:
    return [
        Evidence(
            verdict=k.verdict,
            domain=k.domain,
            tier=k.trust_tier,
            excerpt=k.excerpt,
            observed_at=k.observed_at,
        )
        for k in c.checks
    ]


def _expires(
    c: StoredClaim,
    policies: dict[tuple[EntityType, str], PolicyRow],
    confirmations: dict[uuid.UUID, list[Evidence]],
) -> datetime:
    """TTL from the later of the claim and its newest supporting check (spec 13). An
    authority-of-record claim (spec 15) has no checks of its own: its clock runs with its
    place's `walk_minutes` checks, like its score does."""
    policy = policies[(c.entity_type, c.attribute)]
    checks = _evidence(c)
    if policy.authority_of_record:
        checks = [*checks, *confirmations.get(c.entity_id, [])]
    return clock_start(c.observed_at, checks) + timedelta(days=policy.ttl_days)


def _confirmations(claims: Sequence[StoredClaim]) -> dict[uuid.UUID, list[Evidence]]:
    """The checks of each place's `walk_minutes` claims (what confirms the place)."""
    out: dict[uuid.UUID, list[Evidence]] = {}
    for c in claims:
        if c.entity_type is EntityType.NEARBY_PLACE and c.attribute == "walk_minutes":
            out.setdefault(c.entity_id, []).extend(_evidence(c))
    return out


def _unrenewed(
    winners: dict[_Key, StoredClaim],
    policies: dict[tuple[EntityType, str], PolicyRow],
    inp: GateInput,
    confirmations: dict[uuid.UUID, list[Evidence]],
) -> dict[_Key, StoredClaim]:
    """Accepted optional fields whose refresh has finished without renewing them: still
    inside the refresh window. They are un-accepted (spec 13); required fields are left to
    the stale rule."""
    window = inp.now + timedelta(days=inp.window_days)
    return {
        key: c
        for key, c in winners.items()
        if c.status is ClaimStatus.ACCEPTED
        and c.author_role is not None
        and not policies[(c.entity_type, c.attribute)].required
        and c.attribute in inp.refreshed
        and _expires(c, policies, confirmations) < window
    }


def _score(
    claims: Sequence[StoredClaim],
    policies: dict[tuple[EntityType, str], PolicyRow],
    now: datetime,
    settings: ScoringSettings,
    deferred_stale: frozenset[str] = frozenset(),
) -> dict[uuid.UUID, Score]:
    scored = score(
        [
            ScoringClaim(
                id=c.id,
                entity_type=c.entity_type,
                entity_id=c.entity_id,
                attribute=c.attribute,
                value=c.value,
                domain=c.domain,
                tier=c.trust_tier,
                excerpt=c.excerpt,
                author=c.author_role,
                observed_at=c.observed_at,
                checks=_evidence(c),
            )
            for c in claims
        ],
        ttl_days={k: p.ttl_days for k, p in policies.items()},
        now=now,
        settings=settings,
        deferred_stale=deferred_stale,
        authority_of_record=[k for k, p in policies.items() if p.authority_of_record],
    )
    return {s.claim_id: s for s in scored}


def _acceptable(claim: StoredClaim, s: Score, policy: PolicyRow) -> bool:
    if claim.author_role is None:  # human claims are accepted directly
        return s.status is ClaimStatus.VERIFIED
    return (
        s.status is ClaimStatus.VERIFIED
        and s.independent_sources >= policy.min_sources
        and s.confidence >= policy.confidence_threshold
    )


def _rank(claim: StoredClaim, s: Score) -> tuple[float, int, int, str, str]:
    """Best first: confidence, source tier, independent sources, then a stable order."""
    return (
        -s.confidence,
        claim.trust_tier,
        -s.independent_sources,
        claim.url,
        canonical_json(claim.value),
    )


def _promotable(
    claims: Sequence[StoredClaim],
    scores: dict[uuid.UUID, Score],
    policies: dict[tuple[EntityType, str], PolicyRow],
    sources: SourcesConfig,
) -> str | None:
    """The domain of the official URL about to be accepted, if it may be promoted."""
    ok = [
        c
        for c in claims
        if c.attribute == "official_url"
        and _acceptable(c, scores[c.id], policies[(c.entity_type, c.attribute)])
    ]
    if not ok:
        return None
    winner = min(ok, key=lambda c: _rank(c, scores[c.id]))
    domain = registrable_domain(str(winner.value))
    if domain is None or domain in sources.never_official:
        return None
    rule = sources.domains.get(domain)
    if rule is not None and rule.source_type is not SourceType.OFFICIAL_SITE:
        return None
    return domain


def _boost(claim: StoredClaim, domain: str) -> StoredClaim:
    checks = [
        k.model_copy(update={"trust_tier": 1}) if k.domain == domain else k for k in claim.checks
    ]
    tier = 1 if claim.domain == domain else claim.trust_tier
    return claim.model_copy(update={"trust_tier": tier, "checks": checks})


def _subway_places(claims: Sequence[StoredClaim]) -> frozenset[uuid.UUID]:
    """Entity ids of the hotel's subway stations, by the kind stored on the place row (a claim
    that carries no kind is a station: only the station was a place before spec 15)."""
    return frozenset(
        c.entity_id
        for c in claims
        if c.entity_type is EntityType.NEARBY_PLACE
        and c.place_kind in (None, PlaceKind.SUBWAY_STATION)
    )


def _station(
    groups: dict[_Key, list[StoredClaim]],
    winners: dict[_Key, StoredClaim],
    required: Sequence[str],
    subway: frozenset[uuid.UUID],
) -> uuid.UUID | None:
    """The subway station the hotel is judged on: most required facts accepted, then nearest.
    Only `subway_station` rows count: a restaurant with an accepted `walk_minutes` (spec 15)
    is never the station."""
    places = {k[1] for k in groups if k[0] is EntityType.NEARBY_PLACE and k[1] in subway}

    def rank(place: uuid.UUID) -> tuple[int, int, str]:
        won = [a for a in required if (EntityType.NEARBY_PLACE, place, a) in winners]
        walk = winners.get((EntityType.NEARBY_PLACE, place, "walk_minutes"))
        claims = sorted(
            f"{c.url}|{canonical_json(c.value)}"
            for k, group in groups.items()
            if k[1] == place
            for c in group
        )
        minutes = int(str(walk.value)) if walk else 1_000
        return (-len(won), minutes, claims[0])

    return min(places, key=rank) if places else None


def _reason(
    etype: EntityType,
    attribute: str,
    group: Sequence[StoredClaim],
    winner: StoredClaim | None,
    scores: dict[uuid.UUID, Score],
    policy: PolicyRow,
    outcome: Literal["accepted", "failed", "optional_not_accepted"],
) -> FieldReason:
    """What decided one field, naming the winning (or else best) claim's scoring rule."""
    best = winner or min(group, key=lambda c: _rank(c, scores[c.id]), default=None)
    s = None if best is None else scores[best.id]
    return FieldReason(
        entity_type=etype.value,
        attribute=attribute,
        rule_id=NO_CLAIM if s is None else s.rule_id,
        confidence=None if s is None else s.confidence,
        threshold=policy.confidence_threshold,
        independent_sources=0 if s is None else s.independent_sources,
        min_sources=policy.min_sources,
        claim_id=None if best is None else best.id,
        outcome=outcome,
    )


def _review(
    attribute: str,
    group: Sequence[StoredClaim],
    scores: dict[uuid.UUID, Score],
    reason: FieldReason,
) -> ReviewEntry:
    results = [scores[c.id] for c in group]
    why = ReviewReason.LOW_CONFIDENCE
    if any(s.status is ClaimStatus.CONFLICTED for s in results):
        why = ReviewReason.CONFLICT
    elif any(
        s.status is ClaimStatus.VERIFIED and s.independent_sources < reason.min_sources
        for s in results
    ):
        why = ReviewReason.SINGLE_SOURCE
    return ReviewEntry(
        attribute=attribute,
        reason=why,
        claim_id=reason.claim_id,
        detail={
            "attribute": attribute,
            "rule": reason.rule_id,
            "confidence": reason.confidence,
            "threshold": reason.threshold,
            "independent_sources": reason.independent_sources,
            "min_sources": reason.min_sources,
        },
    )


def _missing(attribute: str, reason: FieldReason) -> ReviewEntry:
    """No claim at all for an optional field: a person is asked to find it."""
    return ReviewEntry(
        attribute=attribute,
        reason=ReviewReason.MISSING,
        claim_id=None,
        detail={"attribute": attribute, "rule": reason.rule_id},
    )
