"""The gate: the pure decision truth table, then what `apply` writes."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import JsonValue

from nychotels.domain.models import (
    AgentRole,
    ClaimStatus,
    Decision,
    EntityType,
    PlaceKind,
    Verdict,
)
from nychotels.pipeline import gate
from nychotels.settings import load_neighborhoods, load_settings, load_sources
from nychotels.store.gate_rows import PolicyRow, PublishedHotel, StoredCheck, StoredClaim

NOW = datetime.now(UTC)
HOTEL = uuid.UUID(int=1)
PLACE = uuid.UUID(int=2)
EDISON_GEO = {"lat": 40.75934, "lng": -73.98612}
LONG = "Hotel Edison is an Art Deco landmark at 228 West 47th Street in Times Square"


def _policy(entity: EntityType, attribute: str, req: bool, conf: float) -> PolicyRow:
    return PolicyRow(
        entity_type=entity,
        attribute=attribute,
        required=req,
        min_sources=2,
        confidence_threshold=conf,
        ttl_days=365,
    )


H, P = EntityType.HOTEL, EntityType.NEARBY_PLACE
# architecture §5
POLICIES = [
    _policy(H, "name", True, 0.90),
    _policy(H, "address_line1", True, 0.90),
    _policy(H, "postal_code", False, 0.80),
    _policy(H, "official_url", False, 0.85),
    _policy(H, "geo", True, 0.80),
    _policy(H, "neighborhood_id", True, 0.80),
    _policy(P, "walk_minutes", True, 0.80),
    _policy(P, "lines", True, 0.90),
]


def check(
    domain: str = "gov-test.com",
    tier: int = 1,
    verdict: Verdict = Verdict.SUPPORTS,
    excerpt: str = "short quote",
) -> StoredCheck:
    return StoredCheck(verdict=verdict, domain=domain, trust_tier=tier, excerpt=excerpt)


def claim(
    attribute: str,
    value: JsonValue,
    *,
    checks: Sequence[StoredCheck] | None = None,
    domain: str = "claim-test.com",
    tier: int = 1,
    author: AgentRole | None = AgentRole.EXPLORER,
    excerpt: str = "claimed quote",
    status: ClaimStatus = ClaimStatus.PENDING,
    entity: EntityType = H,
) -> StoredClaim:
    return StoredClaim(
        id=uuid.uuid4(),
        entity_type=entity,
        entity_id=HOTEL if entity is H else PLACE,
        attribute=attribute,
        value=value,
        status=status,
        domain=domain,
        url=f"https://{domain}/{attribute}",
        trust_tier=tier,
        excerpt=excerpt,
        author_role=author,
        observed_at=NOW,
        checks=[check()] if checks is None else list(checks),
    )


def complete(**replace: StoredClaim | None) -> list[StoredClaim]:
    """Claims that publish; `attribute=None` drops one, `attribute=claim` swaps it."""
    system: dict[str, Any] = {"author": AgentRole.SYSTEM}
    claims: dict[str, StoredClaim | None] = {
        "name": claim("name", "Hotel Edison"),
        "address_line1": claim("address_line1", "228 West 47th Street"),
        "official_url": claim("official_url", "https://www.edisonhotelnyc.com"),
        "geo": claim("geo", dict(EDISON_GEO), **system),
        "neighborhood_id": claim("neighborhood_id", 1, **system),
        "walk_minutes": claim("walk_minutes", 3, entity=P, **system),
        "lines": claim("lines", ["N", "R"], entity=P, **system),
    }
    claims.update(replace)
    return [c for c in claims.values() if c is not None]


def decide(
    claims: list[StoredClaim],
    published: Sequence[PublishedHotel] = (),
    station: uuid.UUID | None = PLACE,
) -> gate.Plan:
    return gate.decide(
        gate.GateInput(
            hotel_id=HOTEL,
            claims=claims,
            station=station,
            policies=POLICIES,
            published=list(published),
            now=NOW,
        ),
        load_settings().scoring,
        load_sources(),
        load_neighborhoods(),
    )


def test_complete_hotel_publishes_with_minimum_confidence() -> None:
    plan = decide(complete())
    assert plan.decision is Decision.PUBLISHED and not plan.reviews
    assert len(plan.accepted) == 7
    assert plan.confidence == min(u.confidence for u in plan.updates) == 0.92
    assert all(u.expires_at is not None for u in plan.updates)


LONG_COPY = claim(
    "name", "Hotel Edison", excerpt=LONG, checks=[check("copy-test.com", excerpt=LONG)]
)


@pytest.mark.parametrize(
    ("name_claim", "reason", "rule"),
    [
        (None, "low_confidence", "no_claim"),
        (claim("name", "Hotel Edison", checks=[]), "low_confidence", "unsupported"),
        # identical text on two domains is one source
        (LONG_COPY, "low_confidence", "unsupported"),
        (
            claim(
                "name",
                "Hotel Edison",
                checks=[check(), check("other-test.com", verdict=Verdict.CONTRADICTS)],
            ),
            "conflict",
            "blocking_contradiction",
        ),
        # verified, but 0.75 (tier 3) is under the 0.90 threshold
        (
            claim("name", "Hotel Edison", tier=3, checks=[check(tier=3)]),
            "low_confidence",
            "supported",
        ),
    ],
)
def test_a_failing_required_field_goes_to_review(
    name_claim: StoredClaim | None, reason: str, rule: str
) -> None:
    plan = decide(complete(name=name_claim))
    assert plan.decision is Decision.QUEUED_FOR_REVIEW
    assert [(r.attribute, r.reason.value, r.detail["rule"]) for r in plan.reviews] == [
        ("name", reason, rule)
    ]
    assert "name" not in {a.attribute for a in plan.accepted}
    assert len(plan.accepted) == 6  # the rest still projects


def test_single_source_reason_when_too_few_independent_sources() -> None:
    strict = [p.model_copy(update={"min_sources": 3}) for p in POLICIES[:1]] + POLICIES[1:]
    plan = gate.decide(
        gate.GateInput(
            hotel_id=HOTEL,
            claims=complete(),
            station=PLACE,
            policies=strict,
            published=[],
            now=NOW,
        ),
        load_settings().scoring,
        load_sources(),
        load_neighborhoods(),
    )
    assert [(r.attribute, r.reason.value) for r in plan.reviews] == [("name", "single_source")]


def test_missing_station_fact_reports_that_fact() -> None:
    plan = decide(complete(lines=None))
    assert [r.attribute for r in plan.reviews] == ["lines"]
    assert plan.confidence == 0.0


def test_human_claim_is_accepted_directly() -> None:
    plan = decide(complete(name=claim("name", "The Edison", author=None, checks=[])))
    assert plan.decision is Decision.PUBLISHED
    assert [a.value for a in plan.accepted if a.attribute == "name"] == ["The Edison"]


def test_one_winner_per_field_by_confidence_then_tier_then_url() -> None:
    low = claim("name", "Hotel Edison", domain="a-test.com", tier=2, checks=[check(tier=1)])
    high = claim("name", "Hotel Edison", domain="z-test.com", tier=1)
    plan = decide([*complete(name=None), low, high])
    assert [a.claim_id for a in plan.accepted if a.attribute == "name"] == [high.id]
    statuses = {u.claim_id: u.status for u in plan.updates}
    assert statuses[low.id] is ClaimStatus.VERIFIED


def test_previous_accepted_claim_is_superseded_by_the_new_winner() -> None:
    old = claim(
        "name",
        "Hotel Edison",
        status=ClaimStatus.ACCEPTED,
        tier=2,
        checks=[check(tier=2)],
    )
    new = claim("name", "Hotel Edison", author=None, checks=[])
    plan = decide([*complete(name=None), old, new])
    update = {u.claim_id: u for u in plan.updates}[old.id]
    assert (update.status, update.superseded_by) == (ClaimStatus.SUPERSEDED, new.id)


def _url_hotel(url_checks: Sequence[StoredCheck], url: str) -> list[StoredClaim]:
    """Name claimed on the official domain at tier 3: only promotion can accept it."""
    domain = "edisonhotelnyc.com"
    return complete(
        name=claim("name", "Hotel Edison", domain=domain, tier=3, checks=[check(tier=2)]),
        official_url=claim("official_url", url, tier=3, checks=url_checks),
    )


def test_accepted_official_url_promotes_its_domain_before_other_fields() -> None:
    plan = decide(_url_hotel([check(tier=2)], "https://www.edisonhotelnyc.com"))
    assert plan.promote_domain == "edisonhotelnyc.com"
    assert plan.decision is Decision.PUBLISHED
    url_id = next(a.claim_id for a in plan.accepted if a.attribute == "official_url")
    assert {u.claim_id: u.confidence for u in plan.updates}[url_id] == 0.85  # not boosted


def test_a_claimed_look_alike_url_gains_no_tier() -> None:
    plan = decide(_url_hotel([], "https://www.edisonhotelnyc.com"))  # claimed, unsupported
    assert plan.promote_domain is None
    # the URL is optional (it never blocks publishing) but a person is asked for it
    assert {r.attribute for r in plan.reviews} == {"name", "official_url"}
    assert plan.required == [
        "name",
        "address_line1",
        "geo",
        "neighborhood_id",
        "walk_minutes",
        "lines",
    ]


@pytest.mark.parametrize(
    "url",
    ["https://www.booking.com/hotel/edison", "https://en.wikipedia.org/wiki/Hotel_Edison"],
)
def test_aggregator_domains_are_never_promoted(url: str) -> None:
    assert decide(_url_hotel([check(tier=1)], url)).promote_domain is None


def test_accepted_point_outside_the_area_rejects() -> None:
    away = claim(
        "geo", {"lat": 40.7447, "lng": -73.9485}, author=AgentRole.SYSTEM
    )  # Long Island City
    plan = decide(complete(geo=away, neighborhood_id=None))
    assert plan.decision is Decision.REJECTED
    assert plan.reasons[0].rule_id == "outside_area"
    assert not plan.accepted and not plan.reviews and plan.promote_domain is None


def test_unaccepted_point_cannot_reject() -> None:
    away = claim("geo", {"lat": 40.7447, "lng": -73.9485}, author=AgentRole.SYSTEM, checks=[])
    assert decide(complete(geo=away)).decision is Decision.QUEUED_FOR_REVIEW


def _other(name: str, address: str, lat: float = 40.0, lng: float = -73.0) -> PublishedHotel:
    return PublishedHotel(
        id=uuid.uuid4(),
        dedupe_key="x|y",
        name=name,
        address_line1=address,
        lat=lat,
        lng=lng,
    )


@pytest.mark.parametrize(
    ("other", "duplicate"),
    [
        (_other("Hotel Edison", "228 W 47th St"), True),  # same name and address
        (_other("The Edison Hotel", "1 Elsewhere", **EDISON_GEO), True),  # 0 m, same name
        (_other("Hotel Riu", "1 Elsewhere", **EDISON_GEO), False),  # next door, other hotel
        (_other("Edison Hotel", "1 Elsewhere"), False),  # same name far away
    ],
)
def test_duplicate_of_a_published_hotel_is_rejected(other: PublishedHotel, duplicate: bool) -> None:
    plan = decide(complete(), [other])
    assert (plan.decision is Decision.REJECTED) is duplicate


def _url_reviews(plan: gate.Plan) -> list[tuple[str, uuid.UUID | None]]:
    return [(r.reason.value, r.claim_id) for r in plan.reviews if r.attribute == "official_url"]


def test_hotel_in_review_without_an_official_url_gets_a_missing_item() -> None:
    plan = decide(complete(name=None, official_url=None))
    assert plan.decision is Decision.QUEUED_FOR_REVIEW
    assert _url_reviews(plan) == [("missing", None)]
    assert "official_url" not in plan.required


def test_unproven_official_url_is_low_confidence_and_a_contradicted_one_conflicts() -> None:
    weak = claim("official_url", "https://www.edisonhotelnyc.com", checks=[])
    plan = decide(complete(name=None, official_url=weak))
    assert _url_reviews(plan) == [("low_confidence", weak.id)]

    contested = claim(
        "official_url",
        "https://www.edisonhotelnyc.com",
        checks=[check(), check("other-test.com", verdict=Verdict.CONTRADICTS)],
    )
    plan = decide(complete(name=None, official_url=contested))
    assert _url_reviews(plan) == [("conflict", contested.id)]


def test_no_official_url_item_when_published_rejected_or_accepted() -> None:
    assert not _url_reviews(decide(complete(official_url=None)))  # published without it
    assert not _url_reviews(decide(complete(name=None)))  # URL accepted, name in review
    away = claim("geo", {"lat": 40.7447, "lng": -73.9485}, author=AgentRole.SYSTEM)
    rejected = decide(complete(geo=away, neighborhood_id=None, official_url=None))
    assert rejected.decision is Decision.REJECTED and not rejected.reviews


# --------------------------------------------------------------------------- #
# spec 13: optional facts
# --------------------------------------------------------------------------- #
OPTIONAL = [
    _policy(H, "brand", False, 0.85),
    _policy(H, "room_count", False, 0.85),
    _policy(H, "check_in_time", False, 0.85),
    _policy(H, "check_out_time", False, 0.85),
    _policy(H, "pets_allowed", False, 0.85),
]


def decide_with_optional(claims: list[StoredClaim]) -> gate.Plan:
    return gate.decide(
        gate.GateInput(
            hotel_id=HOTEL,
            claims=claims,
            station=PLACE,
            policies=POLICIES + OPTIONAL,
            published=[],
            now=NOW,
        ),
        load_settings().scoring,
        load_sources(),
        load_neighborhoods(),
    )


def test_hotel_without_optional_facts_still_publishes() -> None:
    plan = decide_with_optional(complete())
    assert plan.decision is Decision.PUBLISHED and plan.confidence == 0.92


def test_optional_facts_never_change_hotel_confidence_or_block() -> None:
    details: dict[str, Any] = {"author": AgentRole.DETAILS}
    weak = claim("room_count", 300, checks=[], **details)  # single source: not accepted
    strong = claim("check_in_time", "15:00", checks=[check(), check("ota-test.com", 2)], **details)
    plan = decide_with_optional([*complete(), weak, strong])
    assert plan.decision is Decision.PUBLISHED and plan.confidence == 0.92
    accepted = {a.attribute for a in plan.accepted}
    assert "check_in_time" in accepted and "room_count" not in accepted
    assert not any(r.attribute == "room_count" for r in plan.reviews)


# ----------------------------------------------------------------------------- spec 15
FOOD = uuid.UUID(int=3)
LOCAL = [
    _policy(P, "category_detail", False, 0.85).model_copy(
        update={"min_sources": 1, "authority_of_record": True}
    ),
    _policy(P, "inspection_grade", False, 0.85).model_copy(
        update={"min_sources": 1, "authority_of_record": True}
    ),
]


def food_claims(walk: int = 1, *, cross_checked: bool = True) -> list[StoredClaim]:
    """A restaurant 1 minute away: a places walk claim (DOHMH, checked against OSM) and the
    agency's own cuisine and grade claims."""
    own: dict[str, Any] = {
        "entity": P,
        "author": AgentRole.PLACES,
        "domain": "cityofnewyork.us",
        "excerpt": "a csv line",
    }
    osm = [check("overpass-api.de", 2)] if cross_checked else []
    claims = [
        claim("walk_minutes", walk, checks=osm, **own),
        claim("category_detail", "Pizza", checks=[], **own),
        claim("inspection_grade", {"grade": "A", "date": "2026-03-04"}, checks=[], **own),
    ]
    return [
        c.model_copy(update={"entity_id": FOOD, "place_kind": PlaceKind.RESTAURANT}) for c in claims
    ]


def decide_local(claims: list[StoredClaim], station: uuid.UUID | None = PLACE) -> gate.Plan:
    return gate.decide(
        gate.GateInput(
            hotel_id=HOTEL,
            claims=claims,
            station=station,
            policies=POLICIES + LOCAL,
            published=[],
            now=NOW,
        ),
        load_settings().scoring,
        load_sources(),
        load_neighborhoods(),
    )


def test_a_food_place_is_never_the_hotels_station() -> None:
    station = [c.model_copy(update={"place_kind": PlaceKind.SUBWAY_STATION}) for c in complete()]
    plan = decide_local(
        [*station, *food_claims(walk=1)]
    )  # the restaurant is nearer than the station
    assert plan.decision is Decision.PUBLISHED and plan.confidence == 0.92
    values = {(a.entity_id, a.attribute): a.value for a in plan.accepted}
    assert values[(PLACE, "walk_minutes")] == 3 and values[(FOOD, "walk_minutes")] == 1


def test_food_place_claims_without_a_station_cannot_publish_a_hotel() -> None:
    claims = [c for c in complete() if c.entity_type is H] + food_claims()
    plan = decide_local(claims, station=None)
    assert plan.decision is Decision.QUEUED_FOR_REVIEW  # no subway station facts
    assert {r.attribute for r in plan.reviews} == {"walk_minutes", "lines"}  # the station's, only


def test_authority_claims_are_accepted_only_for_a_place_two_publishers_confirmed() -> None:
    base = [c.model_copy(update={"place_kind": PlaceKind.SUBWAY_STATION}) for c in complete()]
    plan = decide_local([*base, *food_claims()])
    accepted = {(a.entity_id, a.attribute) for a in plan.accepted}
    assert {
        (FOOD, "walk_minutes"),
        (FOOD, "category_detail"),
        (FOOD, "inspection_grade"),
    } <= accepted
    by_id = {u.claim_id: u for u in plan.updates}
    cuisine = next(c for c in food_claims() if c.attribute == "category_detail")
    del cuisine  # claims are rebuilt per call: look the update up by attribute instead
    got = [a for a in plan.accepted if a.attribute == "category_detail"]
    assert len(got) == 1 and by_id[got[0].claim_id].confidence == 0.92
    lone = decide_local([*base, *food_claims(cross_checked=False)])
    lone_accepted = {(a.entity_id, a.attribute) for a in lone.accepted}
    assert not lone_accepted & {(FOOD, "walk_minutes"), (FOOD, "category_detail")}
    assert lone.decision is Decision.PUBLISHED and lone.confidence == 0.92  # hotel unaffected
    assert not any(r.attribute in ("category_detail", "inspection_grade") for r in lone.reviews)


# ----------------------------------------------------------------- issue #7: three stations
SECOND = uuid.UUID(int=4)


def second_station(walk: int = 1, *, conflicted: bool = False) -> list[StoredClaim]:
    """A 2nd station, a shorter walk than the closest's; `conflicted` disputes its lines."""
    dispute = [check(), check("other-test.com", verdict=Verdict.CONTRADICTS)]
    claims = [
        claim("walk_minutes", walk, entity=P, author=AgentRole.SYSTEM),
        claim(
            "lines",
            ["A"],
            entity=P,
            author=AgentRole.SYSTEM,
            checks=dispute if conflicted else None,
        ),
    ]
    return [c.model_copy(update={"entity_id": SECOND}) for c in claims]


def test_ac4_a_conflicted_second_station_neither_blocks_nor_is_reviewed() -> None:
    plan = decide([*complete(), *second_station(conflicted=True)])
    assert plan.decision is Decision.PUBLISHED and not plan.reviews
    assert plan.confidence == 0.92
    assert plan.unverified_places == [SECOND]  # one fact accepted is not enough


def test_ac4_a_station_with_both_facts_is_verified() -> None:
    plan = decide([*complete(), *second_station()])
    assert plan.decision is Decision.PUBLISHED and not plan.unverified_places


def test_ac5_a_conflicted_closest_is_not_replaced_by_the_second() -> None:
    disputed = claim(
        "lines",
        ["N", "R"],
        entity=P,
        author=AgentRole.SYSTEM,
        checks=[check(), check("other-test.com", verdict=Verdict.CONTRADICTS)],
    )
    plan = decide([*complete(lines=disputed), *second_station()])
    assert plan.decision is Decision.QUEUED_FOR_REVIEW
    assert [(r.attribute, r.claim_id) for r in plan.reviews] == [("lines", disputed.id)]
    assert plan.unverified_places == [PLACE]


def test_ac5_a_closest_station_without_claims_does_not_promote_the_second() -> None:
    hotel = [c for c in complete() if c.entity_type is H]
    plan = decide([*hotel, *second_station()])  # the station in the input is PLACE
    assert plan.decision is Decision.QUEUED_FOR_REVIEW
    assert [(r.attribute, r.detail["rule"]) for r in plan.reviews] == [
        ("walk_minutes", "no_claim"),
        ("lines", "no_claim"),
    ]
