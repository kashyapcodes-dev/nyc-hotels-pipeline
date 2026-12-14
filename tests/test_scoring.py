"""Truth table for pipeline/scoring.py (architecture §6). Pure: no DB."""

from __future__ import annotations

import ast
import itertools
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from nychotels.domain.models import AgentRole, ClaimStatus, EntityType, Verdict
from nychotels.pipeline import scoring
from nychotels.pipeline.scoring import Evidence, Score, ScoringClaim, hotel_confidence, score
from nychotels.settings import load_settings

SETTINGS = load_settings().scoring
NOW = datetime(2026, 11, 29, tzinfo=UTC)
HOTEL = uuid.uuid4()
TTL = {(EntityType.HOTEL, a): 365 for a in ("name", "address_line1", "geo")}
LONG = "the hotel sits at 228 West 47th Street in the heart of Times Square district"


def claim(
    *checks: Evidence,
    tier: int = 3,
    value: Any = "228 West 47th Street",
    attribute: str = "address_line1",
    author: AgentRole | None = AgentRole.EXPLORER,
    domain: str = "claim.com",
    excerpt: str = "228 West 47th Street",
    age_days: int = 0,
) -> ScoringClaim:
    return ScoringClaim(
        id=uuid.uuid4(),
        entity_type=EntityType.HOTEL,
        entity_id=HOTEL,
        attribute=attribute,
        value=value,
        domain=domain,
        tier=tier,
        excerpt=excerpt,
        author=author,
        observed_at=NOW - timedelta(days=age_days),
        checks=checks,
    )


def yes(domain: str, tier: int = 3, excerpt: str = "228 West 47th Street") -> Evidence:
    return Evidence(verdict=Verdict.SUPPORTS, domain=domain, tier=tier, excerpt=excerpt)


def no(domain: str, tier: int = 3) -> Evidence:
    return Evidence(verdict=Verdict.CONTRADICTS, domain=domain, tier=tier, excerpt="1 Fake St")


NOTHING = Evidence(verdict=Verdict.INSUFFICIENT)


def scores(*claims: ScoringClaim) -> list[Score]:
    return score(claims, ttl_days=TTL, now=NOW, settings=SETTINGS)


def one(c: ScoringClaim) -> tuple[ClaimStatus, float, str]:
    [s] = scores(c)
    return s.status, s.confidence, s.rule_id


V, C, U = ClaimStatus.VERIFIED, ClaimStatus.CONFLICTED, ClaimStatus.INSUFFICIENT


@pytest.mark.parametrize(
    ("c", "expected"),
    [
        # best tier among claim + supports
        (claim(yes("a.com", 1)), (V, 0.92, "supported")),
        (claim(yes("a.com", 2)), (V, 0.85, "supported")),
        (claim(yes("a.com", 3)), (V, 0.75, "supported")),
        (claim(yes("a.com", 3), tier=1), (V, 0.92, "supported")),
        # extra domain bonus and cap
        (claim(yes("a.com"), yes("b.com")), (V, 0.78, "supported")),
        (claim(yes("a.com", 1), yes("b.com"), yes("c.com"), yes("d.com")), (V, 0.97, "supported")),
        # same domain twice is one source
        (claim(yes("a.com"), yes("a.com")), (V, 0.75, "supported")),
        # blocking vs lower-tier dissent
        (claim(yes("a.com", 2), no("b.com", 2)), (C, 0.20, "blocking_contradiction")),
        (claim(yes("a.com", 2), no("b.com", 1)), (C, 0.20, "blocking_contradiction")),
        (claim(yes("a.com", 2), no("b.com", 3)), (V, 0.85, "supported")),
        # unsupported: tier 1 claim vs other; dissent judged against the claim's tier
        (claim(NOTHING, tier=1), (U, 0.50, "unsupported")),
        (claim(NOTHING, tier=2), (U, 0.35, "unsupported")),
        (claim(), (U, 0.35, "unsupported")),
        (claim(no("a.com", 2), tier=1), (U, 0.50, "unsupported")),
        (claim(no("a.com", 3), tier=3), (C, 0.20, "blocking_contradiction")),
        # a domain saying both counts only as a contradiction
        (claim(yes("a.com"), no("a.com")), (C, 0.20, "blocking_contradiction")),
        # system and human claims
        (claim(yes("a.com", 2), tier=1, author=AgentRole.SYSTEM), (V, 0.92, "system_cross_check")),
        (claim(no("a.com", 2), tier=1, author=AgentRole.SYSTEM), (U, 0.50, "unsupported")),
        (
            claim(no("a.com", 1), tier=1, author=AgentRole.SYSTEM),
            (C, 0.20, "blocking_contradiction"),
        ),
        (claim(no("a.com", 1), author=None), (V, 1.0, "human")),
        # stale
        (claim(yes("a.com", 1), age_days=366), (V, 0.46, "supported+stale")),
        (claim(yes("a.com", 1), age_days=365), (V, 0.92, "supported")),
        (claim(author=None, age_days=400), (V, 0.5, "human+stale")),
    ],
)
def test_truth_table(c: ScoringClaim, expected: tuple[ClaimStatus, float, str]) -> None:
    assert one(c) == expected


def test_syndicated_long_excerpts_are_one_source() -> None:
    [s] = scores(claim(yes("a.com", 3, LONG), yes("b.com", 2, LONG.upper())))
    assert (s.confidence, s.independent_sources) == (0.85, 2)  # one source, best tier


def test_copy_of_the_claims_own_excerpt_adds_nothing() -> None:
    [s] = scores(claim(yes("a.com", 1, LONG), excerpt=LONG))
    assert (s.status, s.independent_sources) == (U, 1)


def test_short_identical_excerpts_stay_independent() -> None:
    [s] = scores(claim(yes("a.com"), yes("b.com")))  # same short quote as the claim too
    assert (s.status, s.independent_sources) == (V, 3)


def test_competing_verified_values_are_both_conflicted() -> None:
    a = claim(yes("a.com", 1), value="228 West 47th Street")
    b = claim(yes("b.com", 1), value="1 Fake Street", domain="other.com")
    same = claim(yes("c.com", 1), value="228 W 47th St")
    out = scores(a, b, same)
    assert [(s.status, s.confidence, s.rule_id) for s in out] == [(C, 0.2, "competing_values")] * 3


def test_unverified_competitor_does_not_conflict() -> None:
    a = claim(yes("a.com", 1))
    b = claim(value="1 Fake Street")
    assert [s.status for s in scores(a, b)] == [V, U]


def test_human_value_stands_against_competitors() -> None:
    human = claim(author=None, value="1 New Street")
    agent = claim(yes("a.com", 1))
    assert [s.status for s in scores(human, agent)] == [V, C]


def test_competition_is_per_field() -> None:
    a = claim(yes("a.com", 1))
    b = claim(yes("b.com", 1), attribute="name", value="Hotel Edison")
    assert [s.status for s in scores(a, b)] == [V, V]


def test_adding_a_contradiction_never_raises_confidence() -> None:
    """Exhaustive over small evidence sets: claim tier, supports, dissent, staleness."""
    domains = ["a.com", "b.com"]
    atoms = [f(d, t) for f in (yes, no) for d in domains for t in (1, 2, 3)]
    atoms += [yes("c.com", t, LONG) for t in (1, 3)]
    extra = [no(d, t) for d in [*domains, "c.com", "z.com"] for t in (1, 2, 3)]
    authors = [AgentRole.EXPLORER, AgentRole.SYSTEM, None]
    for n in range(4):
        for checks in itertools.combinations(atoms, n):
            for tier, author in itertools.product((1, 2, 3), authors):
                before = one(claim(*checks, tier=tier, author=author))[1]
                for added in extra:
                    after = one(claim(*checks, added, tier=tier, author=author))[1]
                    assert after <= before, (checks, added, tier, author)


def test_hotel_confidence_is_the_minimum() -> None:
    assert hotel_confidence([0.92, 0.85, 0.97]) == 0.85
    assert hotel_confidence([0.92, None]) == 0.0
    assert hotel_confidence([]) == 0.0


def test_scoring_imports_no_harness_agents_or_store() -> None:
    tree = ast.parse(Path(scoring.__file__).read_text())
    modules = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
    ours = {m.split(".")[1] for m in modules if m.startswith("nychotels.")}
    assert ours == {"domain", "settings"}


# ----------------------------------------------------------------------------- spec 15
PLACE = uuid.UUID(int=77)
AGENCY = "cityofnewyork.us"
AUTH = {(EntityType.NEARBY_PLACE, "inspection_grade"), (EntityType.NEARBY_PLACE, "category_detail")}
PLACE_TTL = {
    (EntityType.NEARBY_PLACE, a): 90
    for a in ("walk_minutes", "inspection_grade", "category_detail")
}


def place_claim(
    attribute: str,
    *checks: Evidence,
    domain: str = AGENCY,
    tier: int = 1,
    author: AgentRole | None = AgentRole.PLACES,
    age_days: int = 0,
    place: uuid.UUID = PLACE,
) -> ScoringClaim:
    return ScoringClaim(
        id=uuid.uuid4(),
        entity_type=EntityType.NEARBY_PLACE,
        entity_id=place,
        attribute=attribute,
        value=3 if attribute == "walk_minutes" else "x",
        domain=domain,
        tier=tier,
        excerpt="a csv line",
        author=author,
        observed_at=NOW - timedelta(days=age_days),
        checks=checks,
    )


def place_scores(*claims: ScoringClaim) -> dict[str, Score]:
    out = score(claims, ttl_days=PLACE_TTL, now=NOW, settings=SETTINGS, authority_of_record=AUTH)
    return {c.attribute: s for c, s in zip(claims, out, strict=True)}


def confirmed_walk(**kw: Any) -> ScoringClaim:
    return place_claim("walk_minutes", yes("overpass-api.de", 2), **kw)


def test_scoring_version_was_bumped_for_the_authority_rule() -> None:
    assert SETTINGS.scoring_version == "2026-12-02.1"
    assert SETTINGS.authority_domains == ("cityofnewyork.us",)


def test_places_claims_cross_checked_by_another_domain_are_verified_like_system_claims() -> None:
    got = place_scores(confirmed_walk())["walk_minutes"]
    assert (got.status, got.confidence, got.rule_id, got.independent_sources) == (
        V, 0.92, "system_cross_check", 2,
    )  # fmt: skip
    assert place_scores(place_claim("walk_minutes"))["walk_minutes"].status is U


def test_agency_record_is_verified_when_the_place_is_confirmed_by_two_publishers() -> None:
    got = place_scores(
        confirmed_walk(),
        place_claim("inspection_grade"),
        place_claim("category_detail"),
    )
    for attribute in ("inspection_grade", "category_detail"):
        s = got[attribute]
        assert (s.status, s.confidence, s.rule_id, s.independent_sources) == (
            V, 0.92, "authority_of_record", 1,
        )  # fmt: skip


def test_agency_record_is_insufficient_when_the_place_is_not_confirmed() -> None:
    alone = place_scores(place_claim("walk_minutes"), place_claim("inspection_grade"))
    assert (alone["inspection_grade"].status, alone["inspection_grade"].rule_id) == (
        U, "authority_unconfirmed",
    )  # fmt: skip
    contradicted = place_claim("walk_minutes", no("registry.example.gov", 1))
    got = place_scores(contradicted, place_claim("category_detail"))
    assert got["walk_minutes"].status is C and got["category_detail"].status is U
    other_place = place_scores(
        confirmed_walk(place=uuid.UUID(int=78)), place_claim("inspection_grade")
    )  # another place's confirmation does not count
    assert other_place["inspection_grade"].status is U


def test_a_source_that_is_not_the_issuing_agency_never_qualifies() -> None:
    got = place_scores(
        confirmed_walk(),
        place_claim("inspection_grade", domain="overpass-api.de", tier=2),
        place_claim("category_detail", domain="yelp.example", tier=3),
    )
    assert got["inspection_grade"].status is U and got["category_detail"].status is U


def test_authority_rule_never_touches_human_claims_or_other_fields() -> None:
    human = place_scores(place_claim("inspection_grade", author=None))["inspection_grade"]
    assert (human.status, human.rule_id) == (V, "human")
    plain = score(
        [claim(yes("a.com", 1), yes("b.com", 2))], ttl_days=TTL, now=NOW, settings=SETTINGS,
        authority_of_record=AUTH,
    )  # fmt: skip
    assert plain[0].rule_id == "supported"


def test_authority_claim_renews_with_the_places_confirmation() -> None:
    old = NOW - timedelta(days=100)
    stale_walk = confirmed_walk(age_days=100)
    fresh_check = Evidence(
        verdict=Verdict.SUPPORTS, domain="overpass-api.de", tier=2, excerpt="q", observed_at=NOW
    )
    renewed_walk = place_claim("walk_minutes", fresh_check, age_days=100)
    grade_old = place_claim("inspection_grade", age_days=100)
    stale = place_scores(stale_walk, grade_old)["inspection_grade"]
    renewed = place_scores(renewed_walk, grade_old)["inspection_grade"]
    assert stale.rule_id.endswith("+stale") and stale.confidence == round(
        0.92 * SETTINGS.stale_multiplier, 3
    )
    assert renewed.rule_id == "authority_of_record" and renewed.confidence == 0.92
    assert old < NOW
