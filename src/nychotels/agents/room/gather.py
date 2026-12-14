"""Room agent (spec 14): `gather_rooms(hotel, ctx) -> RoomGather`.

Mirrors the explorer: one scout run (search + `fetch_page`, sees reviewer notes) finds pages
on the hotel's own website; one tool-less extractor run per page reports items
`{room_name, attribute, value, evidence_quote}` for the room attributes and the hotel's last
renovation year, value as the page states it. Findings only: the room runner decides which
items stand (official domain, cap of 8 room types) and passes each to `evidence/record.py`.
The hotel's website is a hint to the scout inside an untrusted block; it grants no trust.

A failed scout fails the gather (the task is retried). A failed extractor run loses only its
page. Extractors never see the reviewer's notes.
"""

from __future__ import annotations

import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from nychotels.agents.common.pipeline import role_pair, scout_then_extract
from nychotels.agents.common.results import CostedResult
from nychotels.agents.common.scout import PromptText, ScoutContext, guidance_notes
from nychotels.agents.room.prompts import EXTRACT_SYSTEM, PROMPT_VERSION, SCOUT_SYSTEM
from nychotels.domain.models import AgentRole, Guidance
from nychotels.harness import untrusted
from nychotels.settings import ModelRole

AGENT_VERSION = "room-1"
ROOM_ATTRIBUTES = ("name", "sq_ft", "bed_config", "max_occupancy")
HOTEL_ATTRIBUTE = "last_renovation_year"

type RoomAttribute = Literal["name", "sq_ft", "bed_config", "max_occupancy", "last_renovation_year"]


class RoomItem(BaseModel):
    """One fact a page stated about a room type (or, for the renovation year, the hotel)."""

    model_config = ConfigDict(frozen=True)

    room_name: str | None = Field(
        description="The room type's name as the page writes it; null for last_renovation_year."
    )
    attribute: RoomAttribute = Field(description="Which fact this value is.")
    value: str = Field(description="The value exactly as the page states it.")
    evidence_quote: str = Field(
        description="A short verbatim passage from the page that states the value."
    )


class RoomExtraction(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[RoomItem] = Field(description="One entry per fact the page states.")


SCOUT, EXTRACTOR = role_pair(
    role=AgentRole.ROOM,
    prefix="room",
    version=AGENT_VERSION,
    prompt_version=PROMPT_VERSION,
    scout_model=ModelRole.ROOM_SCOUT,
    extract_model=ModelRole.ROOM_EXTRACT,
    scout_system=SCOUT_SYSTEM,
    extract_system=EXTRACT_SYSTEM,
    output_model=RoomExtraction,
    max_pages=5,
)


class RoomHint(BaseModel):
    """What the room agent is told: the hotel and its accepted website. Never trust."""

    model_config = ConfigDict(frozen=True)

    hotel_id: uuid.UUID
    name: str
    address: str | None
    official_url: str
    official_domain: str
    guidance: list[Guidance] = Field(default_factory=list[Guidance])


class RoomFinding(BaseModel):
    """One stated fact with its quote and provenance. Not yet a claim."""

    model_config = ConfigDict(frozen=True)

    room_name: str | None
    attribute: RoomAttribute
    value: str
    evidence_quote: str
    snapshot_id: int
    url: str
    domain: str
    agent_run_id: uuid.UUID


class RoomGather(CostedResult):
    """Findings in page order, then extraction order."""

    findings: list[RoomFinding]
    pages: int
    notes: list[str] = Field(default_factory=list[str])
    failure: str | None = None  # the scout failed: retry the task


def _scout_task(hotel: RoomHint, max_chars: int) -> PromptText:
    parts = [
        f"Hotel: {hotel.name}",
        f"Address: {hotel.address or 'unknown'}",
        f"The hotel's own website domain: {hotel.official_domain}",
        "The hotel's website, as accepted earlier:\n"
        + untrusted.wrap(hotel.official_url, "earlier finding", max_chars=max_chars),
    ]
    notes = guidance_notes(hotel.guidance)
    if notes:
        parts.append(notes)
    return PromptText(text="\n".join(parts))


async def gather_rooms(hotel: RoomHint, ctx: ScoutContext) -> RoomGather:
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
        return RoomGather(findings=[], pages=0, runs=staged.runs, failure=staged.failure)
    findings = [
        RoomFinding(
            room_name=item.room_name,
            attribute=item.attribute,
            value=item.value,
            evidence_quote=item.evidence_quote,
            snapshot_id=snap.id,
            url=snap.url,
            domain=snap.domain,
            agent_run_id=result.run_id,
        )
        for snap, result in staged.extracted
        for item in result.output.items
    ]
    return RoomGather(findings=findings, pages=staged.pages, runs=staged.runs, notes=staged.notes)
