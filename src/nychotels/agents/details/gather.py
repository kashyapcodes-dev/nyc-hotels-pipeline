"""Details agent (spec 13): `gather_details(hotel, ctx) -> GatherResult`.

Mirrors the explorer: one scout run (search + `fetch_page`, sees reviewer notes) finds pages;
one tool-less extractor run per page reports `brand`, `room_count`, `check_in_time`,
`check_out_time`, `pets_allowed`, `mandatory_fee` and `pet_fee` (spec 17) with a verbatim quote
(a fee with several components quotes one line per component). Findings only: the details runner
passes each to `evidence/record.py`, which parses the value (an unknown brand is rejected) and
checks the quote. The hotel's website, when known, is a hint to the scout inside an untrusted
block; it grants no trust (the gate promotes the official domain only after acceptance).

A failed scout fails the gather (the task is retried). A failed extractor run loses only
its page. Extractors never see the reviewer's notes.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field

from nychotels.agents.common.pipeline import role_pair, scout_then_extract
from nychotels.agents.common.results import Finding, GatherResult
from nychotels.agents.common.schemas import extraction_model
from nychotels.agents.common.scout import PromptText, ScoutContext, guidance_notes
from nychotels.agents.details.prompts import PROMPT_VERSION, SCOUT_SYSTEM, extract_system
from nychotels.domain.fields import get_field
from nychotels.domain.models import AgentRole, EntityType, Guidance
from nychotels.harness import untrusted
from nychotels.settings import ModelRole

AGENT_VERSION = "details-1"
ATTRIBUTES = [
    "brand",
    "room_count",
    "check_in_time",
    "check_out_time",
    "pets_allowed",
    "mandatory_fee",
    "pet_fee",
]
FIELDS = [get_field(EntityType.HOTEL, a) for a in ATTRIBUTES]

SCOUT, EXTRACTOR = role_pair(
    role=AgentRole.DETAILS,
    prefix="details",
    version=AGENT_VERSION,
    prompt_version=PROMPT_VERSION,
    scout_model=ModelRole.DETAILS_SCOUT,
    extract_model=ModelRole.DETAILS_EXTRACT,
    scout_system=SCOUT_SYSTEM,
    extract_system=extract_system(ATTRIBUTES),
    output_model=extraction_model(FIELDS, "DetailsExtraction"),
)


class DetailsHint(BaseModel):
    """What the details agent is told: identity (accepted, or the explorer's claim / the seed
    hint), never trust."""

    model_config = ConfigDict(frozen=True)

    hotel_id: uuid.UUID
    name: str
    address: str | None
    official_url: str | None
    attributes: list[str] = Field(default_factory=lambda: list(ATTRIBUTES))
    guidance: list[Guidance] = Field(default_factory=list[Guidance])


def _scout_task(hotel: DetailsHint, max_chars: int) -> PromptText:
    parts = [
        f"Hotel: {hotel.name}",
        f"Address: {hotel.address or 'unknown'}",
        f"Facts wanted: {', '.join(hotel.attributes)}",
    ]
    if hotel.official_url:
        parts.append(
            "The hotel's website, as found earlier (may be wrong):\n"
            + untrusted.wrap(hotel.official_url, "earlier finding", max_chars=max_chars)
        )
    notes = guidance_notes(hotel.guidance)
    if notes:
        parts.append(notes)
    return PromptText(text="\n".join(parts))


async def gather_details(hotel: DetailsHint, ctx: ScoutContext) -> GatherResult:
    wanted: Sequence[str] = [a for a in ATTRIBUTES if a in hotel.attributes] or ATTRIBUTES
    staged = await scout_then_extract(
        SCOUT,
        EXTRACTOR,
        scout_task=_scout_task(hotel, ctx.deps.untrusted_max_chars),
        extract_task=f"Hotel: {hotel.name}\nAddress: {hotel.address or 'unknown'}",
        guidance=hotel.guidance,
        ctx=ctx.agent,
        deps=ctx.deps,
    )
    if staged.failure:
        return GatherResult(
            findings=[], not_found=[], pages=0, runs=staged.runs, failure=staged.failure
        )
    findings = [
        Finding(
            attribute=c.attribute,
            value=c.value,
            evidence_quote=c.evidence_quote,
            snapshot_id=snap.id,
            url=snap.url,
            agent_run_id=result.run_id,
        )
        for snap, result in staged.extracted
        for c in result.output.claims
        if c.attribute in wanted
    ]
    stated = {f.attribute for f in findings}
    return GatherResult(
        findings=findings,
        not_found=[a for a in wanted if a not in stated],
        pages=staged.pages,
        runs=staged.runs,
        notes=staged.notes,
    )
