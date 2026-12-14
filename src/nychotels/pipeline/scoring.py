"""Claim status and confidence (architecture §6). Pure: no I/O, no model, no writes.

`score(claims, ttl_days=..., now=..., settings=...)` takes every live claim of a hotel with
its verifications and returns one `Score` per claim, naming the rule that decided it. The
only production caller is `gate.evaluate` (spec 06).

Per claim, from its verifications (sibling claims never count as support):
- identical excerpts of `syndication_min_words` or more words are one source, and a copy of
  the claim's own excerpt is none;
- a domain that both supports and contradicts counts only as a contradiction;
- a contradiction blocks when its tier is equal to or better than the best supporting tier
  (the claim's own tier when nothing supports it).

Then across claims of one field: non-matching `verified` values are all `conflicted`
(a human claim stands). Claims older than the field's TTL have their confidence multiplied;
the TTL clock starts at the later of the claim and its newest supporting verification
(`clock_start`), and the penalty is deferred for fields whose refresh is in flight.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta

from pydantic import JsonValue

from nychotels.domain.base import StrictFrozenModel
from nychotels.domain.collapse import collapse_sources
from nychotels.domain.fields import get_field
from nychotels.domain.models import SYSTEM_CLASS, AgentRole, ClaimStatus, EntityType, Verdict
from nychotels.settings import ScoringSettings

# rule ids (recorded in gate reasons; `explain` prints them)
HUMAN = "human"
SYSTEM_CROSS_CHECK = "system_cross_check"
AUTHORITY = "authority_of_record"
AUTHORITY_UNCONFIRMED = "authority_unconfirmed"
PLACE_CONFIRMED_ATTRIBUTE = "walk_minutes"  # the place-level claim two publishers agree on
SUPPORTED = "supported"
BLOCKED = "blocking_contradiction"
UNSUPPORTED = "unsupported"
COMPETING = "competing_values"
STALE_SUFFIX = "+stale"


class Evidence(StrictFrozenModel):
    """One verification row. `domain`, `tier` and `excerpt` are None when insufficient.
    `observed_at` (when it was written) renews the claim's TTL clock when it supports."""

    verdict: Verdict
    domain: str | None = None
    tier: int | None = None
    excerpt: str | None = None
    observed_at: datetime | None = None


class ScoringClaim(StrictFrozenModel):
    id: uuid.UUID
    entity_type: EntityType
    entity_id: uuid.UUID
    attribute: str
    value: JsonValue
    domain: str
    tier: int
    excerpt: str
    author: AgentRole | None  # None = human
    observed_at: datetime
    checks: Sequence[Evidence] = ()


class Score(StrictFrozenModel):
    claim_id: uuid.UUID
    status: ClaimStatus
    confidence: float
    independent_sources: int  # the claim's source plus collapsed supporting sources
    rule_id: str


def clock_start(observed_at: datetime, checks: Sequence[Evidence]) -> datetime:
    """Where a claim's TTL clock starts: the later of the claim's own observation and its
    newest supporting verification (spec 13). A new verification never changes the value."""
    supports = [
        e.observed_at
        for e in checks
        if e.verdict is Verdict.SUPPORTS and e.domain is not None and e.observed_at is not None
    ]
    return max([observed_at, *supports])


def score(
    claims: Sequence[ScoringClaim],
    *,
    ttl_days: Mapping[tuple[EntityType, str], int],
    now: datetime,
    settings: ScoringSettings,
    deferred_stale: Collection[str] = (),
    authority_of_record: Collection[tuple[EntityType, str]] = (),
) -> list[Score]:
    """One Score per claim, in input order. `deferred_stale` names fields whose refresh is
    in flight: their stale penalty waits until the refresh ends (spec 13).
    `authority_of_record` lists the fields a government agency vouches for in its own record
    (spec 15; see `_authority`)."""
    alone = [_score_alone(c, settings) for c in claims]
    competed: list[Score] = []
    for claim, result in zip(claims, alone, strict=True):
        if _loses_to_competitor(claim, result, claims, alone):
            result = result.model_copy(
                update={
                    "status": ClaimStatus.CONFLICTED,
                    "confidence": settings.conflicted,
                    "rule_id": COMPETING,
                }
            )
        competed.append(result)
    out: list[Score] = []
    for claim, result in zip(claims, competed, strict=True):
        checks = claim.checks
        if (claim.entity_type, claim.attribute) in authority_of_record:
            result, confirming = _authority(claim, result, claims, competed, settings)
            # its clock runs with the place's confirmation: a new cross-check renews it
            checks = [*checks, *(confirming.checks if confirming else [])]
        ttl = timedelta(days=ttl_days[(claim.entity_type, claim.attribute)])
        stale = now - clock_start(claim.observed_at, checks) > ttl
        if stale and claim.attribute not in deferred_stale:
            result = result.model_copy(
                update={
                    "confidence": result.confidence * settings.stale_multiplier,
                    "rule_id": result.rule_id + STALE_SUFFIX,
                }
            )
        out.append(result.model_copy(update={"confidence": round(result.confidence, 3)}))
    return out


def hotel_confidence(required: Sequence[float | None]) -> float:
    """Minimum over the required fields; a field with no accepted claim (None) counts 0."""
    return min((c or 0.0 for c in required), default=0.0)


# --------------------------------------------------------------------------- #
def _score_alone(claim: ScoringClaim, s: ScoringSettings) -> Score:
    def result(status: ClaimStatus, confidence: float, rule: str, sources: int) -> Score:
        return Score(
            claim_id=claim.id,
            status=status,
            confidence=confidence,
            independent_sources=sources,
            rule_id=rule,
        )

    if claim.author is None:
        return result(ClaimStatus.VERIFIED, s.human, HUMAN, 1)

    supports = _collapse(claim, s.syndication_min_words)
    against = [
        (e.domain, e.tier)
        for e in claim.checks
        if e.verdict is Verdict.CONTRADICTS and e.tier is not None
    ]
    disputed = {domain for domain, _ in against}
    # Blocking is judged against every support, disputed or not, so that adding a
    # contradiction can never lower the bar and raise confidence.
    bar = min((tier for group in supports for _, tier in group), default=claim.tier)
    clean = [[(d, t) for d, t in group if d not in disputed] for group in supports]
    clean = [group for group in clean if group]
    sources = 1 + len(clean)

    if any(tier <= bar for _, tier in against):
        return result(ClaimStatus.CONFLICTED, s.conflicted, BLOCKED, sources)
    if not clean:
        confidence = s.insufficient_tier1 if claim.tier == 1 else s.insufficient_other
        return result(ClaimStatus.INSUFFICIENT, confidence, UNSUPPORTED, sources)
    if claim.author in SYSTEM_CLASS:
        return result(ClaimStatus.VERIFIED, s.system_cross_check, SYSTEM_CROSS_CHECK, sources)
    best = min(claim.tier, *(tier for group in clean for _, tier in group))
    confidence = s.tier_confidence[best] + s.extra_domain_bonus * (len(clean) - 1)
    return result(ClaimStatus.VERIFIED, min(confidence, s.confidence_cap), SUPPORTED, sources)


def _authority(
    claim: ScoringClaim,
    alone: Score,
    claims: Sequence[ScoringClaim],
    results: Sequence[Score],
    s: ScoringSettings,
) -> tuple[Score, ScoringClaim | None]:
    """Authority-of-record rule (spec 15). The issuing agency is the source of its own record
    (the claim's domain is on `[scoring] authority_domains`), so the attribute needs no second
    publisher; but only for a place two publishers already confirmed: the same place's
    `walk_minutes` claim is `verified` by a system-class cross-check from another domain.
    Then the claim is `verified` at its tier's confidence (and the confirming claim is returned,
    for the TTL clock); otherwise `insufficient`. A human claim and a contradicted claim keep
    their own score."""
    if claim.author is None or alone.status is ClaimStatus.CONFLICTED:
        return alone, None
    confirming = next(
        (
            other
            for other, theirs in zip(claims, results, strict=True)
            if other.entity_id == claim.entity_id
            and other.attribute == PLACE_CONFIRMED_ATTRIBUTE
            and theirs.status is ClaimStatus.VERIFIED
            and theirs.rule_id == SYSTEM_CROSS_CHECK
            and theirs.independent_sources >= 2
        ),
        None,
    )
    if confirming is not None and claim.domain in s.authority_domains:
        verified = alone.model_copy(
            update={
                "status": ClaimStatus.VERIFIED,
                "confidence": s.tier_confidence[claim.tier],
                "independent_sources": 1,
                "rule_id": AUTHORITY,
            }
        )
        return verified, confirming
    insufficient = alone.model_copy(
        update={
            "status": ClaimStatus.INSUFFICIENT,
            "confidence": s.insufficient_tier1 if claim.tier == 1 else s.insufficient_other,
            "rule_id": AUTHORITY_UNCONFIRMED,
        }
    )
    return insufficient, None


def _collapse(claim: ScoringClaim, min_words: int) -> list[list[tuple[str, int]]]:
    """Supporting (domain, tier) pairs grouped into sources (`domain/collapse.py`);
    the claim's own domain and copies of its own long excerpt are dropped."""
    return collapse_sources(
        [
            (e.domain, e.tier, e.excerpt or "")
            for e in claim.checks
            if e.verdict is Verdict.SUPPORTS and e.domain is not None and e.tier is not None
        ],
        min_words,
        own_domain=claim.domain,
        own_text=claim.excerpt,
    )


def _loses_to_competitor(
    claim: ScoringClaim,
    result: Score,
    claims: Sequence[ScoringClaim],
    results: Sequence[Score],
) -> bool:
    if claim.author is None or result.status is not ClaimStatus.VERIFIED:
        return False
    spec = get_field(claim.entity_type, claim.attribute)
    return any(
        other.id != claim.id
        and (other.entity_id, other.attribute) == (claim.entity_id, claim.attribute)
        and theirs.status is ClaimStatus.VERIFIED
        and not spec.matches(claim.value, other.value)
        for other, theirs in zip(claims, results, strict=True)
    )
