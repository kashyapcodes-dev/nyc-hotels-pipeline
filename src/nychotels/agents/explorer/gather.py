"""Explorer, identity only (MVP): `gather(hotel, ctx) -> GatherResult`.

One scout run finds and fetches pages; one extractor run per page reports `name`,
`address_line1`, `postal_code`, `official_url` with a verbatim quote. The result is
findings only: nothing is validated or written here (the explorer runner passes each
finding to `evidence/record.py`). A claimed official URL grants no trust; the gate promotes
the official domain only after the claim is accepted (architecture §6).

A failed scout fails the gather (the task is retried). A failed extractor run loses only
its page. Reviewer hints (architecture §6): the scout sees the notes, code fetches the
links on top of the scout's pages; extractors never see the notes.
"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, ConfigDict, Field

from nychotels.agents.common.pipeline import role_pair, scout_then_extract
from nychotels.agents.common.results import Finding, GatherResult
from nychotels.agents.common.schemas import extraction_model
from nychotels.agents.common.scout import PromptText, ScoutContext, guidance_notes
from nychotels.agents.explorer.prompts import PROMPT_VERSION, SCOUT_SYSTEM, extract_system
from nychotels.domain.fields import get_field
from nychotels.domain.models import AgentRole, EntityType, Guidance
from nychotels.settings import ModelRole

AGENT_VERSION = "explorer-1"
ATTRIBUTES = ["name", "address_line1", "postal_code", "official_url"]
FIELDS = [get_field(EntityType.HOTEL, a) for a in ATTRIBUTES]

SCOUT, EXTRACTOR = role_pair(
    role=AgentRole.EXPLORER,
    prefix="explorer",
    version=AGENT_VERSION,
    prompt_version=PROMPT_VERSION,
    scout_model=ModelRole.EXPLORER_SCOUT,
    extract_model=ModelRole.EXPLORER_EXTRACT,
    scout_system=SCOUT_SYSTEM,
    extract_system=extract_system(ATTRIBUTES),
    output_model=extraction_model(FIELDS, "IdentityExtraction"),
)


class HotelHint(BaseModel):
    """What the explorer is told: seed identity hints, never verified data."""

    model_config = ConfigDict(frozen=True)

    hotel_id: uuid.UUID
    name: str
    seed_address: str | None
    guidance: list[Guidance] = Field(default_factory=list[Guidance])


class _ScoutTask(BaseModel):
    hotel_name: str
    address_hint: str | None
    fields_wanted: list[str]


async def gather(hotel: HotelHint, ctx: ScoutContext) -> GatherResult:
    scout_task = _ScoutTask(
        hotel_name=hotel.name, address_hint=hotel.seed_address, fields_wanted=ATTRIBUTES
    )
    notes = guidance_notes(hotel.guidance)
    task_in = (
        scout_task
        if notes is None
        else PromptText(text=f"{scout_task.model_dump_json(indent=2)}\n{notes}")
    )
    hint = hotel.seed_address or "none"
    staged = await scout_then_extract(
        SCOUT,
        EXTRACTOR,
        scout_task=task_in,
        extract_task=f"Hotel: {hotel.name}\nAddress hint (may be wrong; never copy it): {hint}",
        guidance=hotel.guidance,
        ctx=ctx.agent,
        deps=ctx.deps,
        require_pages=True,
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
    ]
    stated = {f.attribute for f in findings}
    return GatherResult(
        findings=findings,
        not_found=[a for a in ATTRIBUTES if a not in stated],
        pages=staged.pages,
        runs=staged.runs,
        notes=staged.notes,
    )
