"""Verifier: `verify(request, ctx) -> VerifyResult`. Returns observations only.

One scout run finds pages (plus any reviewer-supplied links, fetched by code); a tool-less
extractor then reports, per page, what that page states for each claimed value. The verifier
is claim-aware: it sees the value and excerpt, inside an untrusted block. Code contains the
anchoring risk: a claim is never paired with a page from its own domain, claims with matching
values share one call, and the verdict is decided by `evidence/record.py`, not here.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from nychotels.agents.common.extractor import PageInput, make_extractor
from nychotels.agents.common.pipeline import role_pair
from nychotels.agents.common.results import CostedResult, run_cost
from nychotels.agents.common.scout import (
    PromptText,
    ScoutContext,
    guidance_notes,
    guided_pages,
    run_scout,
)
from nychotels.agents.verifier.prompts import (
    EXTRACT_SYSTEM,
    PROMPT_VERSION,
    SCOUT_SYSTEM,
    note_for,
)
from nychotels.domain.fields import get_field
from nychotels.domain.models import AgentRole, EntityType, Guidance
from nychotels.harness import untrusted
from nychotels.harness.agent import Failed
from nychotels.settings import ModelRole
from nychotels.sources.snapshots import Snapshot

AGENT_VERSION = "verifier-1"


class Observed(BaseModel):
    """The extractor's answer: what one page states. No verdict, no number."""

    model_config = ConfigDict(frozen=True)

    observed_value: str | None = Field(description="What the page states, or null.")
    evidence_quote: str | None = Field(description="Verbatim passage with the value, or null.")
    rationale: str = Field(description="One sentence on what the page states.")


SCOUT, EXTRACTOR = role_pair(
    role=AgentRole.VERIFIER,
    prefix="verifier",
    version=AGENT_VERSION,
    prompt_version=PROMPT_VERSION,
    scout_model=ModelRole.VERIFIER_SCOUT,
    extract_model=ModelRole.VERIFIER_EXTRACT,
    scout_system=SCOUT_SYSTEM,
    extract_system=EXTRACT_SYSTEM,
    output_model=Observed,
    show_tier=True,
)


class ClaimToCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    claim_id: uuid.UUID
    entity_type: EntityType
    attribute: str
    value: str
    excerpt: str
    domain: str  # the claim's own source; its pages never count
    # spec 14: which room a room-type claim is about (its name, plus `bed_config` for `sq_ft` and
    # `max_occupancy` claims); None for hotel claims. Shown to the scout and extractor, who
    # report the observation for that room; code still compares and sets the verdict.
    subject: str | None = None


class VerifyRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    hotel_name: str
    claims: list[ClaimToCheck]
    guidance: list[Guidance] = Field(default_factory=list[Guidance])


class Observation(BaseModel):
    """What one run saw for one claim. No value, quote or snapshot = no page to read."""

    model_config = ConfigDict(frozen=True)

    claim_id: uuid.UUID
    agent_run_id: uuid.UUID
    observed_value: str | None = None
    evidence_quote: str | None = None
    snapshot_id: int | None = None
    rationale: str


class VerifyResult(CostedResult):
    observations: list[Observation]
    unchecked: list[uuid.UUID]  # every extractor call failed: no row, retry the task
    pages: int
    notes: list[str] = Field(default_factory=list[str])
    failure: str | None = None  # set when the scout failed: retry the task


def excluded_domains(claims: Sequence[ClaimToCheck]) -> set[str]:
    """A domain no claim could use: the one every claim came from."""
    domains = {c.domain for c in claims}
    return domains if len(domains) == 1 else set()


def group_claims(claims: Sequence[ClaimToCheck]) -> list[list[ClaimToCheck]]:
    """Claims of one field (and one subject) whose values match under its comparator, in claim
    order."""
    groups: list[list[ClaimToCheck]] = []
    for claim in claims:
        spec = get_field(claim.entity_type, claim.attribute)
        for group in groups:
            first = group[0]
            if (
                first.attribute == claim.attribute
                and first.entity_type is claim.entity_type
                and first.subject == claim.subject
                and spec.matches(first.value, claim.value)
            ):
                group.append(claim)
                break
        else:
            groups.append([claim])
    return groups


@dataclass(frozen=True)
class PlannedCheck:
    """One extractor call: a group of matching claims against one page on another domain."""

    claims: list[ClaimToCheck]  # the group's claims whose own domain is not the page's
    snapshot: Snapshot


def plan_checks(claims: Sequence[ClaimToCheck], pages: Sequence[Snapshot]) -> list[PlannedCheck]:
    """Every (group, page) pair with a claim the page may check, in group then page order.
    A claim is never paired with a page from its own domain."""
    planned: list[PlannedCheck] = []
    for group in group_claims(claims):
        for snap in pages:
            eligible = [c for c in group if c.domain != snap.domain]
            if eligible:
                planned.append(PlannedCheck(claims=eligible, snapshot=snap))
    return planned


def _scout_task(request: VerifyRequest, excluded: set[str], max_chars: int) -> PromptText:
    claimed = "\n".join(
        dict.fromkeys(
            f"{c.attribute}{'' if c.subject is None else f' of room {c.subject}'}: {c.value}"
            f" (claimed by {c.domain})"
            for c in request.claims
        )
    )
    parts = [
        f"Hotel: {request.hotel_name}",
        "Claims to check:",
        untrusted.wrap(claimed, "earlier claims", max_chars=max_chars),
    ]
    if excluded:
        parts.append(f"Refused websites: {', '.join(sorted(excluded))}")
    notes = guidance_notes(request.guidance)
    if notes:
        parts.append(notes)
    return PromptText(text="\n".join(parts))


def _extract_task(hotel_name: str, claim: ClaimToCheck, max_chars: int) -> str:
    room = "" if claim.subject is None else f"Room: {claim.subject}\n"
    claimed = f"{room}Claimed value: {claim.value}\nPassage it came from: {claim.excerpt}"
    return (
        f"Hotel: {hotel_name}\n"
        f"Field: {claim.attribute}: {note_for(claim.entity_type, claim.attribute)}\n"
        f"{untrusted.wrap(claimed, 'an earlier claim', max_chars=max_chars)}"
    )


async def verify(request: VerifyRequest, ctx: ScoutContext) -> VerifyResult:
    max_chars = ctx.deps.untrusted_max_chars
    excluded = excluded_domains(request.claims)
    task = _scout_task(request, excluded, max_chars)
    scouted = await run_scout(SCOUT, task, ctx.agent, ctx.deps, excluded_domains=excluded)
    scout_run = scouted.result.run_id
    runs = [run_cost(SCOUT.name, scouted.result)]
    if isinstance(scouted.result, Failed):
        failure = f"scout {scouted.result.kind}: {scouted.result.detail}"
        return VerifyResult(observations=[], unchecked=[], pages=0, runs=runs, failure=failure)

    pages, notes = await guided_pages(
        request.guidance, scouted.pages, excluded, ctx.deps.fetcher, scout_run
    )
    if not pages and scouted.fetch_attempts == 0:
        # a scout that never fetched found nothing: "no page on another domain" would be a lie
        return VerifyResult(
            observations=[],
            unchecked=[],
            pages=0,
            runs=runs,
            notes=notes,
            failure="scout made no fetches",
        )
    extractor = make_extractor(EXTRACTOR, untrusted_max_chars=max_chars)
    store = ctx.deps.snapshots
    observations: list[Observation] = []
    answered: set[uuid.UUID] = set()
    planned = plan_checks(request.claims, pages)
    for check in planned:
        snap = check.snapshot
        page = PageInput(
            task=_extract_task(request.hotel_name, check.claims[0], max_chars),
            page_url=snap.url,
            page_text=store.text(snap.id),
        )
        result = await extractor.run(page, ctx.agent)
        runs.append(run_cost(EXTRACTOR.name, result))
        if isinstance(result, Failed):
            continue
        seen = result.output
        for c in check.claims:
            answered.add(c.claim_id)
            observations.append(
                Observation(
                    claim_id=c.claim_id,
                    agent_run_id=result.run_id,
                    observed_value=seen.observed_value,
                    evidence_quote=seen.evidence_quote,
                    snapshot_id=snap.id,
                    rationale=seen.rationale,
                )
            )
    attempted = {c.claim_id for check in planned for c in check.claims}
    observations += [
        Observation(
            claim_id=c.claim_id,
            agent_run_id=scout_run,
            rationale="no page on another domain was found",
        )
        for c in request.claims
        if c.claim_id not in attempted
    ]
    unanswered = attempted - answered
    return VerifyResult(
        observations=observations,
        unchecked=[c.claim_id for c in request.claims if c.claim_id in unanswered],
        pages=len(pages),
        runs=runs,
        notes=notes,
    )
