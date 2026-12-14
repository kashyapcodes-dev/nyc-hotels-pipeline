"""Summary step (spec 09): accepted facts and stored observations in, a published summary out.
Not a task: `hotels run` drains `v_queue_summary` after the aspects pass (architecture §7).

Loads the hotel's accepted claims, turns them into labelled `Fact`s, loads its in-window
observations from `private.observations` with the pages they cite (spec 18: the summarizer no
longer scouts or extracts), runs the summarizer agents (which write nothing), and stores the
surviving statements with their citations (accepted claims, or editorial snapshots with a
private excerpt). A hotel whose aspects pass has not succeeded is skipped (`aspects pending`).
Zero surviving statements means no summary row and the page renders without the section. The
hotel's status is never touched, and a failure here never blocks publishing.
"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, ConfigDict, Field

from nychotels.agents.review.schemas import Observation
from nychotels.agents.summarizer.schemas import Check, Fact
from nychotels.agents.summarizer.summarize import (
    SummarizeContext,
    SummarizeRequest,
    SummaryResult,
    summarize,
)
from nychotels.domain.aspects import in_window
from nychotels.domain.models import EntityType
from nychotels.harness.tracing import current_trace_id, set_attrs, span
from nychotels.pipeline.roles import RunnerContext
from nychotels.sources.ports import SnapshotReader
from nychotels.sources.snapshots import Snapshot
from nychotels.store.hotel_repo import HotelRepo, HotelRow, NearbyPlaceRepo
from nychotels.store.observation_repo import ObservationRepo
from nychotels.store.summary_repo import AcceptedClaim, NewStatement, NewSummary, SummaryRepo


class SummaryReport(BaseModel):
    """What one hotel's summary run did. Statements are our own prose; never page text."""

    model_config = ConfigDict(frozen=True)

    slug: str
    published: bool
    statements: list[str]
    fact_citations: int = 0
    editorial_citations: int = 0
    failures: dict[Check, int] = Field(default_factory=dict[Check, int])
    dropped: dict[Check, int] = Field(default_factory=dict[Check, int])
    grounding_score: float | None = None
    eligible_themes: list[str] = Field(default_factory=list[str])
    contested_themes: list[str] = Field(default_factory=list[str])
    pages: int = 0
    observations: int = 0
    cost_usd: float = 0.0
    error: str | None = None
    trace_id: str | None = None


ASPECTS_PENDING = "aspects pending"


class StoredInputs(BaseModel):
    """A hotel's in-window stored observations and the pages they cite (spec 18)."""

    model_config = ConfigDict(frozen=True)

    observations: list[Observation]
    pages: list[Snapshot]
    page_texts: dict[int, str] = Field(repr=False)


def stored_inputs(
    repo: ObservationRepo, store: SnapshotReader, hotel_id: uuid.UUID, window_days: int
) -> StoredInputs:
    """In-window observations, oldest first (the order they were found in), with the snapshots
    they cite and those snapshots' text. The own-domain observations are included: the
    summarizer's eligibility is unchanged."""
    now = repo.now()
    kept = [o for o in repo.all_for(hotel_id) if in_window(o.observed_at, now, window_days)]
    snapshot_ids = list(dict.fromkeys(o.snapshot_id for o in kept))
    return StoredInputs(
        observations=[
            Observation(
                snapshot_id=o.snapshot_id,
                domain=o.domain,
                tier=o.tier,
                theme=o.theme,
                stance=o.stance,
                paraphrase=o.paraphrase,
                evidence_quote=o.evidence_quote,
            )
            for o in kept
        ],
        pages=[store.get(i) for i in snapshot_ids],
        page_texts={i: store.text(i) for i in snapshot_ids},
    )


class Facts(BaseModel):
    """The accepted facts of a hotel as the summarizer sees them."""

    model_config = ConfigDict(frozen=True)

    facts: list[Fact]
    attributes: list[str]  # every accepted attribute (corroboration), offered or not
    masks: list[str]  # accepted values to mask in the originality check
    name: str
    address: str | None


_LABELS = {
    "address_line1": "Street address",
    "postal_code": "Postal code",
    "official_url": "Official website",
}


def _text(value: object) -> str:
    return ", ".join(map(str, value)) if isinstance(value, list) else str(value)


def build_facts(claims: list[AcceptedClaim], conn_names: NameLookup, fallback_name: str) -> Facts:
    facts: list[Fact] = []
    masks: list[str] = []
    name = fallback_name
    address: str | None = None

    def add(claim: AcceptedClaim, label: str, value: str) -> None:
        facts.append(
            Fact(
                id=f"F{len(facts) + 1}",
                claim_id=claim.claim_id,
                attribute=claim.attribute,
                label=label,
                value=value,
            )
        )

    for c in claims:
        v = _text(c.value)
        if c.entity_type is EntityType.NEARBY_PLACE:
            station = conn_names.place(c.entity_id)
            masks.append(station)
            if c.attribute == "lines":
                masks += [str(x) for x in (c.value if isinstance(c.value, list) else [])]
                add(c, f"Subway lines at {station}", f"{v} (station: {station})")
            elif c.attribute == "walk_minutes":
                add(c, f"Walk to {station} subway station (estimated)", f"{v} minutes")
        elif c.attribute == "name":
            name = v
            masks.append(v)
            add(c, "Hotel name", v)
        elif c.attribute == "neighborhood_id" and isinstance(c.value, int):
            hood = conn_names.neighborhood(c.value)
            if hood:
                masks.append(hood)
                add(c, "Neighborhood", hood)
        elif c.attribute in _LABELS:
            if c.attribute == "address_line1":
                address = v
            masks.append(v)
            add(c, _LABELS[c.attribute], v)
    return Facts(
        facts=facts,
        attributes=sorted({c.attribute for c in claims}),
        masks=masks,
        name=name,
        address=address,
    )


class NameLookup:
    """Names the facts need from other tables (station, neighborhood)."""

    def __init__(self, places: NearbyPlaceRepo, summaries: SummaryRepo) -> None:
        self._places, self._summaries = places, summaries

    def place(self, place_id: uuid.UUID) -> str:
        return self._places.identity(place_id)[1]

    def neighborhood(self, neighborhood_id: int) -> str | None:
        return self._summaries.neighborhood_name(neighborhood_id)


async def run_summary(hotel: HotelRow, ctx: RunnerContext) -> SummaryReport:
    """Summarize one published hotel and store the result (caller commits)."""
    with span("task.summarizer", hotel_id=str(hotel.id)) as s:
        repo = SummaryRepo(ctx.conn)
        facts = build_facts(
            repo.accepted_claims(hotel.id),
            NameLookup(NearbyPlaceRepo(ctx.conn), repo),
            HotelRepo(ctx.conn).get(hotel.id).name,
        )
        if not facts.facts:
            return SummaryReport(slug=hotel.slug, published=False, statements=[], error="no facts")
        observed = ObservationRepo(ctx.conn, ctx.snapshots.text)
        if not observed.has_succeeded_run(hotel.id):
            set_attrs(s, outcome="aspects_pending")
            return SummaryReport(
                slug=hotel.slug, published=False, statements=[], error=ASPECTS_PENDING
            )
        stored = stored_inputs(observed, ctx.snapshots, hotel.id, ctx.settings.reviews.window_days)
        request = SummarizeRequest(
            hotel_name=facts.name,
            address=facts.address,
            facts=facts.facts,
            mask_values=facts.masks,
            syndication_min_words=ctx.settings.scoring.syndication_min_words,
            accepted_attributes=facts.attributes,
            observations=stored.observations,
            pages=stored.pages,
            page_texts=stored.page_texts,
        )
        agent = ctx.agent_context(hotel.id)
        result = await summarize(
            request,
            SummarizeContext(
                agent=agent, untrusted_max_chars=ctx.settings.harness.untrusted_max_chars
            ),
        )
        published = bool(result.statements) and result.failure is None
        if published and result.writer_run_id is not None:
            repo.publish(_new_summary(hotel.id, result, result.writer_run_id))
        set_attrs(
            s,
            outcome="published" if published else "none",
            statements=len(result.statements),
            cost_usd=result.cost_usd,
        )
        return _report(hotel.slug, result, published)


def _new_summary(hotel_id: uuid.UUID, r: SummaryResult, writer_run: uuid.UUID) -> NewSummary:
    return NewSummary(
        hotel_id=hotel_id,
        template_version=r.prompt_version,
        grounding_score=r.grounding_score,
        agent_run_id=writer_run,
        statements=[
            NewStatement(
                section=st.section.value,
                text=st.text,
                claim_ids=st.claim_ids,
                editorial=[(e.snapshot_id, e.excerpt) for e in st.editorial],
            )
            for st in r.statements
        ],
    )


def _report(slug: str, r: SummaryResult, published: bool) -> SummaryReport:
    return SummaryReport(
        slug=slug,
        published=published,
        statements=[st.text for st in r.statements] if published else [],
        fact_citations=sum(len(st.claim_ids) for st in r.statements) if published else 0,
        editorial_citations=sum(len(st.editorial) for st in r.statements) if published else 0,
        failures=r.failures,
        dropped=r.dropped,
        grounding_score=r.grounding_score,
        eligible_themes=[t.value for t in r.eligible_themes],
        contested_themes=[t.value for t in r.contested_themes],
        pages=r.pages,
        observations=r.observations,
        cost_usd=r.cost_usd,
        error=r.failure,
        trace_id=current_trace_id(),
    )
