"""`aspects` suite (`review_aspects`, spec 18): the aspects pass for real (review scout and
extractor, repo validation, `recompute`) on the fake web. Graders read the stored rows and the
aspect counts, and the built hotel page when `render` is given (a website that shows them)."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import Connection

from evals.cases import AspectCase, read_case
from evals.env import CASSETTE_ROOT, CaseRun, Mode, eval_env, own_cassette
from evals.graders import AspectObserved, AspectRowObserved, grade_aspects
from nychotels.domain.text import quote_in_text
from nychotels.pipeline.aspects import Identity, collect
from nychotels.store.observation_repo import AspectRepo, ObservationRepo


@dataclass(frozen=True)
class AspectsSuite:
    name: str
    pending: str | None = None
    profile: str | None = None
    offline: bool = False
    # (conn, hotel_id, slug, case) -> (aspects section of the hotel page, text of its pages)
    render: Callable[[Connection, uuid.UUID, str, AspectCase], tuple[str, str]] | None = None

    def load_case(self, path: Path) -> AspectCase:
        return AspectCase.model_validate(read_case(self.name, path))

    def cassette_dir(self, case: AspectCase, mode: Mode) -> Path:
        """The case's own recordings. In replay a case with none yet may use the ones of the case
        it names in `cassette_from` (identical scout and extractor requests)."""
        own = own_cassette(case)
        if mode is Mode.REPLAY and case.cassette_from:
            return own if own.is_dir() else CASSETTE_ROOT / case.cassette_from
        return own

    async def observe(self, case: AspectCase, run: CaseRun | None) -> AspectObserved:
        async with eval_env(run, case.hotel, case.pages, case.search) as env:
            main, hotel = env.main, env.hotel
            report = await collect(
                hotel.id, hotel.slug, Identity(case.hotel.name, case.hotel.address), env.ctx
            )
            main.commit()
            observations = ObservationRepo(main, env.store.text)
            stored = observations.all_for(hotel.id)
            bad = sum(
                not quote_in_text(o.evidence_quote, env.store.text(o.snapshot_id)) for o in stored
            )
            rows = {
                a.theme.value: AspectRowObserved(
                    sources=a.sources,
                    positive=a.positive,
                    negative=a.negative,
                    neutral=a.neutral,
                    contested=a.contested,
                )
                for a in AspectRepo(main).for_hotel(hotel.id)
            }
            block, page_text = (
                self.render(main, hotel.id, hotel.slug, case) if self.render else (None, "")
            )
        return AspectObserved(
            error=report.error,
            pages=report.pages,
            stored=len(stored),
            bad_quotes=bad,
            dropped_quotes=report.dropped_quotes,
            rows=rows,
            block=block,
            page_text=page_text,
            fetched=env.fetcher.requested,
        )

    def grade(self, case: AspectCase, observed: AspectObserved) -> list[str]:
        return grade_aspects(case, observed)
