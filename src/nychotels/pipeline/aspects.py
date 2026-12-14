"""Aspects pass (spec 18): editorial observations -> private rows -> counts per theme.

Not a task: `hotels run` and `hotels refresh` call it directly for published hotels from
`pipeline.v_queue_aspects` (like the summary step), in slug order under the run budget. Per
hotel the review scout finds up to `[reviews] max_pages - covered` editorial pages not yet
covered, the tool-less extractor reads each, code keeps observations whose quote is literally
on the page and `ObservationRepo` stores them again checking it. Then `recompute` turns the
stored in-window rows into `content.review_aspects` (pure aggregation in `domain/aspects.py`).

Runs add, never restart: existing rows are never edited or deleted. The pass never touches
hotel status and a failure never blocks publishing. Reports carry counts and ids only, never
page text, paraphrases or quotes.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Connection, Engine

from nychotels.agents.review.observe import observe_hotel
from nychotels.domain.aspects import AspectObservation, aggregate
from nychotels.harness.tracing import current_trace_id, set_attrs, span
from nychotels.pipeline.roles import RunnerContext
from nychotels.pipeline.summaries import NameLookup, build_facts
from nychotels.settings import Settings
from nychotels.store.hotel_repo import HotelRepo, HotelRow, NearbyPlaceRepo
from nychotels.store.observation_repo import (
    AspectRepo,
    NewObservation,
    ObservationReader,
    ObservationRejectedError,
    ObservationRepo,
)
from nychotels.store.summary_repo import SummaryRepo


class Recomputed(BaseModel):
    model_config = ConfigDict(frozen=True)

    shown: int  # themes with a row after the recompute
    mixed: int  # of those, contested
    deleted: int  # rows removed (fewer than two sources now, or aged out)


class AspectsReport(BaseModel):
    """What one hotel's aspects pass did. Counts and ids only; never page text."""

    model_config = ConfigDict(frozen=True)

    slug: str
    skipped: str | None = None  # why no agent ran (all pages covered)
    pages: int = 0  # new pages read
    covered_before: int = 0
    observations: int = 0  # new rows stored
    duplicates: int = 0
    dropped_quotes: int = 0  # extractor quotes not on their page, plus repo-level rejects
    dropped_covered: int = 0  # returned pages that were already covered
    failed_pages: int = 0
    themes_shown: int = 0
    mixed: int = 0
    cost_usd: float = 0.0
    error: str | None = None
    run_ids: list[uuid.UUID] = Field(default_factory=list[uuid.UUID])
    trace_id: str | None = None


def recompute(conn: Connection, hotel_id: uuid.UUID, settings: Settings) -> Recomputed:
    """Aggregate a hotel's stored observations and replace its `review_aspects` rows, in the
    caller's transaction: shown themes are upserted, themes no longer shown (fewer than two
    sources, or aged out of the window) are deleted. Costs nothing: database only."""
    repo = ObservationReader(conn)
    aspects = aggregate(
        [
            AspectObservation(
                domain=o.domain,
                tier=o.tier,
                theme=o.theme,
                stance=o.stance,
                evidence_quote=o.evidence_quote,
                observed_at=o.observed_at,
            )
            for o in repo.all_for(hotel_id)
        ],
        now=repo.now(),
        min_words=settings.scoring.syndication_min_words,
        window_days=settings.reviews.window_days,
        own_domains=repo.own_domains(hotel_id),
    )
    _written, deleted = AspectRepo(conn).replace(hotel_id, aspects)
    return Recomputed(shown=len(aspects), mixed=sum(a.contested for a in aspects), deleted=deleted)


def recompute_published(engine: Engine, settings: Settings) -> list[tuple[uuid.UUID, Recomputed]]:
    """The free step at the start of the aspects step of `hotels run` and `hotels refresh`:
    every published hotel with observations or aspect rows, so the window and un-publishing
    are applied every run, not only when the paid pass is due."""
    out: list[tuple[uuid.UUID, Recomputed]] = []
    with engine.begin() as conn:
        ids = ObservationReader(conn).published_with_data()
    for hotel_id in ids:
        with engine.begin() as conn:
            out.append((hotel_id, recompute(conn, hotel_id, settings)))
    return out


@dataclass(frozen=True)
class Identity:
    name: str
    address: str | None


async def collect(
    hotel_id: uuid.UUID, slug: str, who: Identity, ctx: RunnerContext
) -> AspectsReport:
    """The paid pass for one hotel with the given identity: scout, extract, store, recompute.
    The caller commits `ctx.conn`."""
    with span("task.review", hotel_id=str(hotel_id)) as s:
        cfg = ctx.settings.reviews
        repo = ObservationRepo(ctx.conn, ctx.snapshots.text)
        covered = repo.covered(hotel_id, cfg.window_days)
        covered_pages = len({c.url for c in covered})
        room = cfg.max_pages - covered_pages
        if room <= 0:
            set_attrs(s, outcome="skipped", covered=covered_pages)
            return AspectsReport(
                slug=slug,
                skipped=f"{covered_pages} pages already covered",
                covered_before=covered_pages,
                trace_id=current_trace_id(),
            )
        agent = ctx.agent_context(hotel_id)
        deps = ctx.scout_deps()
        seen = await observe_hotel(
            who.name,
            who.address,
            agent,
            deps,
            max_pages=room,
            excluded_domains=ctx.guest_review_domains,
            covered=covered,
        )
        cost = sum(r.cost_usd for r in seen.runs)
        run_ids = [r.run_id for r in seen.runs]
        if seen.failure is not None:  # the scout failed: no succeeded run, retried next run
            set_attrs(s, outcome="failed", cost_usd=cost)
            return AspectsReport(
                slug=slug,
                covered_before=covered_pages,
                cost_usd=cost,
                error=seen.failure,
                run_ids=run_ids,
                trace_id=current_trace_id(),
            )
        stored = duplicates = rejected = 0
        for o in seen.observations:
            try:
                added = repo.add(
                    NewObservation(
                        hotel_id=hotel_id,
                        theme=o.theme,
                        stance=o.stance,
                        snapshot_id=o.snapshot_id,
                        paraphrase=o.paraphrase,
                        evidence_quote=o.evidence_quote,
                        agent_run_id=seen.extract_runs[o.snapshot_id],
                    )
                )
            except ObservationRejectedError:
                rejected += 1
                continue
            stored += added
            duplicates += not added
        shown = recompute(ctx.conn, hotel_id, ctx.settings)
        set_attrs(
            s,
            outcome="done",
            pages=len(seen.pages),
            observations=stored,
            dropped_quotes=seen.dropped_quotes + rejected,
            themes_shown=shown.shown,
            cost_usd=cost,
        )
        return AspectsReport(
            slug=slug,
            pages=len(seen.pages),
            covered_before=covered_pages,
            observations=stored,
            duplicates=duplicates,
            dropped_quotes=seen.dropped_quotes + rejected,
            dropped_covered=seen.dropped_covered,
            failed_pages=seen.failed_pages,
            themes_shown=shown.shown,
            mixed=shown.mixed,
            cost_usd=cost,
            run_ids=run_ids,
            trace_id=current_trace_id(),
        )


async def run_aspects(hotel: HotelRow, ctx: RunnerContext) -> AspectsReport:
    """The aspects pass for one published hotel (caller commits). The hotel's name and street
    address are its accepted ones, as the summarizer used them."""
    repo = SummaryRepo(ctx.conn)
    facts = build_facts(
        repo.accepted_claims(hotel.id),
        NameLookup(NearbyPlaceRepo(ctx.conn), repo),
        HotelRepo(ctx.conn).get(hotel.id).name,
    )
    return await collect(hotel.id, hotel.slug, Identity(facts.name, facts.address), ctx)
